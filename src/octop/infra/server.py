"""MossworkServer — process-level orchestrator."""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import shutil
import time
from contextlib import AsyncExitStack, closing, suppress
from dataclasses import dataclass
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

from octop.config import MossworkConfig, load_config
from octop.infra.agents.experts.catalog import ExpertCatalog, default_library_root
from octop.infra.agents.manager import AgentManager
from octop.infra.agents.plugins.manager import PluginManager
from octop.infra.agents.subagents.catalog import SubagentCatalog, default_package_root
from octop.infra.cron.manager import CronManager
from octop.infra.db.factory import open_database, should_defer_control_plane_db
from octop.infra.db.migrate import run_migrations
from octop.infra.db.services import SharedServices, build_shared_services
from octop.infra.gateway.gateway import Gateway
from octop.infra.mobile.config_probe import ensure_mobile_capabilities_probed
from octop.infra.proactive.scheduler import ProactiveCareScheduler
from octop.infra.proactive.service import ProactiveCareService
from octop.infra.setup import password_file as _wizard_pw
from octop.infra.setup.password_file import WIZARD_FILE_NAME
from octop.infra.setup.wizard_tokens import WizardTokenStore
from octop.infra.users.manager import UserManager
from octop.infra.utils.paths import PathLayout

if TYPE_CHECKING:
    from octop.infra.agents.execution_backend import ManagedExecutionBackend
    from octop.infra.auth.ldap.service import LdapAuthService
    from octop.infra.auth.ldap.throttle import LdapBindThrottle
    from octop.infra.auth.sso.service import SsoService
    from octop.infra.communication.bridge import CommunicationBridge
    from octop.infra.credentials.broker import CredentialBroker as CredentialBrokerT
    from octop.infra.credentials.service import CredentialService as CredentialServiceT
    from octop.infra.db.services import SharedServices
    from octop.infra.devices.manager import DeviceManager
    from octop.infra.execution.composition import (
        CanonicalProductConfiguration,
        CanonicalProductServices,
    )
    from octop.infra.history.trajectory.service import TrajectoryService

logger = logging.getLogger(__name__)


def _backfill_baseline_permissions(services: SharedServices) -> None:
    """Grant new baseline settings permissions to existing users and role templates.

    ``BASELINE_PERMISSIONS`` only pre-checks newly created users; existing rows
    store their permission list explicitly, and the non-admin ``user_role``
    template seeds permissions for users created via POST /api/users — both
    hold explicit lists, so without this backfill a new key like
    ``credentials`` would stay invisible to everyone but admins. Only adds
    missing baseline keys; never removes admin-customized entries.
    """

    from octop.infra.db.repos.user_roles import UserRoleRepo  # noqa: PLC0415
    from octop.infra.users.permissions import BASELINE_PERMISSIONS  # noqa: PLC0415

    for key in sorted(k for k in BASELINE_PERMISSIONS if k == "credentials"):
        user_repo = services.user_repo
        for user in user_repo.list():
            if user.role == "admin" or key in (user.permissions or []):
                continue
            user_repo.set_permissions(user.id, [*(user.permissions or []), key])

        role_repo = UserRoleRepo(services.db)
        for role in role_repo.list_all():
            if role.is_admin or key in (role.permissions or []):
                continue
            role_repo.update(
                role.user_role_id,
                permissions=[*(role.permissions or []), key],
            )


# Default 100 MiB per active log file before size-triggered rollover (in addition to daily).
DEFAULT_LOG_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_LOG_RETENTION_DAYS = 14


class SizeTimedRotatingFileHandler(TimedRotatingFileHandler):
    """Daily rotation with an optional per-file byte cap (whichever triggers first)."""

    def __init__(
        self,
        filename: str | os.PathLike[str],
        *,
        max_bytes: int = 0,
        compress_rotated: bool = True,
        **kwargs: object,
    ) -> None:
        super().__init__(filename, **kwargs)  # type: ignore[arg-type]
        self.max_bytes = max(0, max_bytes)
        self.compress_rotated = compress_rotated

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if super().shouldRollover(record):
            return True
        if self.max_bytes <= 0:
            return False
        if self.stream is None:
            self.stream = self._open()
        self.stream.flush()
        return self.stream.tell() >= self.max_bytes

    def rotate(self, source: str, dest: str) -> None:
        super().rotate(source, dest)
        if self.compress_rotated:
            # logrotate delaycompress: leave this cycle's dest plain; gzip prior plains.
            delaycompress_rotated_logs(Path(dest).parent, enabled=True, keep=Path(dest))

    def rotation_filename(self, default_name: str) -> str:
        """Avoid overwriting an existing daily backup when size rolls twice same day."""
        if not os.path.exists(default_name) and not os.path.exists(f"{default_name}.gz"):
            return default_name
        index = 1
        while True:
            candidate = f"{default_name}-{index:03d}"
            if not os.path.exists(candidate) and not os.path.exists(f"{candidate}.gz"):
                return candidate
            index += 1


def gzip_rotated_log(path: Path) -> None:
    """Compress a rotated log file to ``{name}.gz`` and remove the plain file."""
    if not path.is_file() or path.suffix == ".gz":
        return
    gz_path = path.with_name(f"{path.name}.gz")
    if gz_path.exists():
        return
    try:
        with path.open("rb") as src, gzip.open(gz_path, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        path.unlink()
    except OSError:
        with suppress(OSError):
            if gz_path.exists():
                gz_path.unlink()


def _parse_log_compress() -> bool:
    raw = (os.environ.get("MOSSWORK_LOG_COMPRESS", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def delaycompress_rotated_logs(
    log_dir: Path,
    *,
    enabled: bool,
    keep: Path | None = None,
) -> None:
    """Gzip older rotated plains; leave ``keep`` (or the newest) uncompressed.

    Matches logrotate ``compress`` + ``delaycompress``: postpone compression of the
    previous log file until the next rotation cycle
    (https://github.com/logrotate/logrotate).
    """
    if not enabled or not log_dir.is_dir():
        return
    plains = [
        entry
        for entry in log_dir.glob("mosswork.log.*")
        if entry.is_file() and not entry.name.endswith(".gz")
    ]
    if not plains:
        return
    keep_path = max(plains, key=lambda p: p.stat().st_mtime) if keep is None else keep
    keep_resolved = keep_path.resolve()
    for entry in plains:
        if entry.resolve() == keep_resolved:
            continue
        gzip_rotated_log(entry)


def _parse_log_retention_days() -> int:
    raw = os.environ.get("MOSSWORK_LOG_RETENTION_DAYS", str(DEFAULT_LOG_RETENTION_DAYS)) or str(
        DEFAULT_LOG_RETENTION_DAYS
    )
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_LOG_RETENTION_DAYS


def _parse_log_max_bytes() -> int:
    raw = os.environ.get("MOSSWORK_LOG_MAX_BYTES", str(DEFAULT_LOG_MAX_BYTES)) or str(
        DEFAULT_LOG_MAX_BYTES
    )
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_LOG_MAX_BYTES


def _build_log_handler(
    log_path: Path,
    retention_days: int,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    compress_rotated: bool = True,
) -> SizeTimedRotatingFileHandler:
    """Create a daily + size-capped rotating file handler with retention."""
    handler = SizeTimedRotatingFileHandler(
        log_path,
        when="midnight",
        interval=1,
        backupCount=retention_days,
        encoding="utf-8",
        max_bytes=max_bytes,
        compress_rotated=compress_rotated,
    )
    # Rotated files get a date suffix, e.g. mosswork.log.2026-07-16
    handler.suffix = "%Y-%m-%d"
    from octop.infra.error_diagnostics import ErrorLogFormatter

    handler.setFormatter(ErrorLogFormatter("%(asctime)s %(levelname)-5s %(name)s — %(message)s"))
    return handler


def _purge_stale_logs(log_dir: Path, retention_days: int) -> None:
    """Delete rotated mosswork log files older than ``retention_days`` (mtime based).

    ``TimedRotatingFileHandler`` only trims by count at rollover time, so a service
    that is offline for a long stretch can accumulate stale files. This purges them
    on startup as a safety net.
    """
    if retention_days <= 0:
        return
    cutoff = time.time() - retention_days * 86400
    for entry in log_dir.glob("mosswork.log.*"):
        if entry.is_file() and entry.stat().st_mtime < cutoff:
            with suppress(OSError):
                entry.unlink()


def _attach_log_handler(target: logging.Logger, handler: TimedRotatingFileHandler) -> None:
    """Add ``handler`` to ``target`` only if an equivalent one is not present yet."""
    if not any(
        isinstance(h, TimedRotatingFileHandler) and h.baseFilename == handler.baseFilename
        for h in target.handlers
    ):
        target.addHandler(handler)


@dataclass
class AppRuntime:
    """Live singletons — constructed after boot."""

    agent_registry: AgentManager
    gateway: Gateway
    cron_manager: CronManager
    user_manager: UserManager
    proactive_scheduler: ProactiveCareScheduler
    trajectory_service: TrajectoryService | None = None
    history_archive: Any | None = None
    bridge_manager: Any | None = None

    def replace_services(self, services: SharedServices, config: MossworkConfig) -> None:
        """Retarget all runtime singletons onto a new SharedServices / config.

        Used when the setup wizard hot-swaps the control-plane DB while empty.
        """
        if self.history_archive is not None:
            raise ValueError("Restart the server to rebind a database with versioned history")
        self.user_manager.replace_services(services)
        self.agent_registry.replace_persistence(services.repos, config)
        self.gateway.replace_repos(services.repos)
        self.cron_manager.replace_repos(services.repos)
        self.proactive_scheduler.replace_persistence(
            config_repo=services.repos.proactive_care_config_repo,
            session_repo=services.repos.session_repo,
            care_push_repo=services.repos.care_push_repo,
        )
        if self.trajectory_service is not None:
            from octop.infra.history.trajectory.store import TrajectoryStore  # noqa: PLC0415

            self.trajectory_service.replace_store(TrajectoryStore(services.trajectory_event_repo))


class MossworkServer:
    def __init__(
        self,
        home: Path | None = None,
        *,
        role: str = "monolith",
        managed_backend: ManagedExecutionBackend | None = None,
        canonical_configuration: CanonicalProductConfiguration | None = None,
    ) -> None:
        from octop.infra.utils.bounded_io import BoundedIO

        if canonical_configuration is not None:
            from octop.infra.execution.composition import CanonicalProductConfiguration

            if type(canonical_configuration) is not CanonicalProductConfiguration:
                raise TypeError("Trusted canonical Product configuration is required")
            if role != "monolith":
                raise ValueError("Canonical Product startup currently supports monolith only")
            if managed_backend is not None:
                raise ValueError(
                    "Canonical startup constructs its backend from the same business bundle"
                )
        self.canonical_configuration = canonical_configuration
        self.canonical: CanonicalProductServices | None = None
        self._canonical_boot_cleanup = AsyncExitStack()
        self.management_io = BoundedIO()
        self.role = role
        self.execution: Any = None
        self._managed_backend = managed_backend
        self.runtime_shards: Any = None
        self._home = home or PathLayout.from_env().root
        self.paths = PathLayout(self._home)
        self.config: MossworkConfig | None = None
        self.services: SharedServices | None = None
        self.app_runtime: AppRuntime | None = None
        self.expert_catalog: ExpertCatalog | None = None
        self.subagent_catalog: SubagentCatalog | None = None
        self.plugin_manager: PluginManager | None = None
        self.wizard_tokens = WizardTokenStore(ttl_seconds=300)
        self.communication: CommunicationBridge | None = None
        self._credential_broker: CredentialBrokerT | None = None
        self.employee_resources: Any = None
        self.devices: DeviceManager | None = None
        self._started = False
        self._started_at: int | None = None
        self._sso_service: SsoService | None = None
        self._ldap_service: LdapAuthService | None = None
        self._ldap_bind_throttle: LdapBindThrottle | None = None
        self._ldap_bind_throttle_services: SharedServices | None = None

    # Backward compat: expose user_manager directly
    @property
    def user_manager(self) -> UserManager | None:
        return self.app_runtime.user_manager if self.app_runtime else None

    @property
    def credential_service(self) -> CredentialServiceT:
        """Per-request credential orchestration (stateless; reads the live bridge)."""
        from octop.infra.credentials.service import CredentialService  # noqa: PLC0415
        from octop.infra.credentials.vault import LocalEncryptedAdapter  # noqa: PLC0415

        services = self.services
        assert services is not None
        return CredentialService(
            template_repo=services.credential_template_repo,
            credential_repo=services.credential_repo,
            binding_repo=services.credential_binding_repo,
            vault=LocalEncryptedAdapter(services.db, services.secret_repo),
            audit=services.audit_repo,
            bridge=self.communication,
        )

    @property
    def credential_broker(self) -> CredentialBrokerT:
        """Process-singleton broker (holds oauth2 states and token caches)."""
        if self._credential_broker is None:
            from octop.infra.credentials.broker import CredentialBroker  # noqa: PLC0415
            from octop.infra.credentials.requirements import (  # noqa: PLC0415
                skill_requirement_info,
            )
            from octop.infra.credentials.vault import LocalEncryptedAdapter  # noqa: PLC0415

            services = self.services
            assert services is not None

            async def skill_metadata(agent_id: str, slug: str) -> Any:
                from octop.infra.skills.documents import agent_skill_document

                doc = await agent_skill_document(self, agent_id, slug)
                if not doc or not doc["enabled"]:
                    return None
                return doc.get("service_metadata", doc["frontmatter"])

            async def skill_digest(
                agent_id: str, slug: str, requirement_id: str | None
            ) -> tuple[str | None, str]:
                from octop.infra.utils.asyncio import offload

                meta = await skill_metadata(agent_id, slug)
                template_ref, digest, _reqs = await offload(
                    skill_requirement_info, meta, services.credential_template_repo, requirement_id
                )
                return template_ref, digest

            from octop.infra.connectors.service import ConnectorService
            from octop.infra.credentials.dialog import CredentialDialog

            connectors = ConnectorService(
                repo=services.repos.connector_repo,
                secret_repo=services.secret_repo,
                settings_repo=services.settings_repo,
                config=services.config,
                credential_store=self.credential_service,
            )

            self._credential_broker = CredentialBroker(
                template_repo=services.credential_template_repo,
                credential_repo=services.credential_repo,
                binding_repo=services.credential_binding_repo,
                vault=LocalEncryptedAdapter(services.db, services.secret_repo),
                audit=services.audit_repo,
                skill_digest=skill_digest,
                skill_metadata=skill_metadata,
                dialog=CredentialDialog(
                    services, self.credential_service, skill_metadata, connectors
                ),
                public_origin=self._public_origin(),
            )
        return self._credential_broker

    def _public_origin(self) -> str:
        import os  # noqa: PLC0415

        env_origin = os.environ.get("MOSSWORK_PUBLIC_ORIGIN", "").strip()
        if env_origin:
            return env_origin.rstrip("/")
        config = self.config
        if config is not None:
            if config.tls.enabled and config.tls.domains:
                return f"https://{config.tls.domains[0]}"
            return f"http://{config.bind_host}:{config.port}"
        return ""

    @property
    def sso_service(self) -> SsoService:
        """Process-level SSO service so discovery/JWKS cache survives across requests."""
        from octop.infra.auth.sso.service import SsoService as SsoServiceCls  # noqa: PLC0415

        if self.services is None or self.user_manager is None:
            raise RuntimeError("SSO service requires a started server with user manager")
        if (
            self._sso_service is None
            or getattr(self._sso_service, "_services", None) is not self.services
            or getattr(self._sso_service, "_user_manager", None) is not self.user_manager
        ):
            self._sso_service = SsoServiceCls(self.services, self.user_manager)
        return self._sso_service

    @property
    def ldap_service(self) -> LdapAuthService:
        """Process-level LDAP service, rebound whenever services are swapped."""
        from octop.infra.auth.ldap.service import (
            LdapAuthService as LdapAuthServiceCls,  # noqa: PLC0415
        )

        if self.services is None or self.user_manager is None:
            raise RuntimeError("LDAP service requires a started server with user manager")
        if (
            self._ldap_service is None
            or getattr(self._ldap_service, "_services", None) is not self.services
            or getattr(self._ldap_service, "_user_manager", None) is not self.user_manager
        ):
            self._ldap_service = LdapAuthServiceCls(self.services, self.user_manager)
        return self._ldap_service

    @property
    def ldap_bind_throttle(self) -> LdapBindThrottle:
        """Process-level brute-force backoff for directory binds."""
        from octop.infra.auth.ldap.throttle import (
            LdapBindThrottle as ThrottleCls,  # noqa: PLC0415
        )

        if self.services is None:
            raise RuntimeError("LDAP throttle requires a started server")
        if (
            self._ldap_bind_throttle is None
            or self._ldap_bind_throttle_services is not self.services
        ):
            config = self.services.config
            self._ldap_bind_throttle = ThrottleCls(
                max_attempts=config.login_max_attempts,
                window_seconds=60,
                block_seconds=config.login_lockout_seconds,
            )
            self._ldap_bind_throttle_services = self.services
        return self._ldap_bind_throttle

    @property
    def database_bound(self) -> bool:
        return self.services is not None and self.app_runtime is not None

    async def start(self) -> None:
        try:
            await self._start()
        except BaseException as failure:
            if self.canonical_configuration is not None:
                # Preserve the original startup rejection/cancellation. Withdrawal
                # closes this controller's resources, never proves native joins.
                try:
                    await self._canonical_boot_cleanup.aclose()
                except BaseException:
                    failure.add_note("Canonical startup resource withdrawal also failed")
                finally:
                    self.services = None
                    self.canonical = None
                    self.execution = None
                    self.app_runtime = None
                    self._started = False
            elif self.role == "worker":
                if self.execution is not None:
                    await self.execution.close(grace=0)
                if self.app_runtime is not None:
                    self._started = True
                    await self.stop()
                elif self.services is not None:
                    self.services.db.close()
            raise

    async def _start(self) -> None:
        if self._started:
            return
        self.paths.ensure_root()
        # fnOS/容器内非 root 用户场景：把用户级 npm 全局 bin 目录（~/.npm-global）
        # 纳入进程 PATH，保证连接器 CLI（wecom-cli / lark-cli）可被检测与调用。
        from octop.infra.connectors.gateway.cli_install import ensure_cli_path  # noqa: PLC0415

        ensure_cli_path()
        from octop.infra.utils.env_file import apply_env_file, env_file_path  # noqa: PLC0415

        apply_env_file(env_file_path(self.paths.root))
        self._setup_logging()
        from octop.infra.backend.grep_safety import install_safe_grep_fallback  # noqa: PLC0415

        install_safe_grep_fallback()
        config = load_config(self.paths.config)
        if self.canonical_configuration is not None:
            # SqlitePool enables WAL in its constructor: this must precede it,
            # migrations and every Product schema initialization.
            self.canonical_configuration.validate_storage(config, self.paths)
        config = ensure_mobile_capabilities_probed(self.paths.config)
        self.config = config

        self.expert_catalog = ExpertCatalog(
            default_library_root(),
            extra_roots=[self.paths.expert_market_dir],
        )
        self.expert_catalog.refresh()
        self.subagent_catalog = SubagentCatalog(default_package_root())
        self.subagent_catalog.refresh()

        from octop.infra.agents.plugins.delivery import use_dependencies

        managed_plugins = self.paths.root / "plugin-releases" / "current"
        if self.role == "worker" and managed_plugins.is_symlink():
            release = managed_plugins.resolve(strict=True)
            use_dependencies(release)
            self.plugin_manager = PluginManager(
                plugins_dir=release / "plugins", config_path=release / "policy.json"
            )
        else:
            self.plugin_manager = PluginManager(
                plugins_dir=self.paths.plugins_dir,
                config_path=self.paths.config,
            )
            if self.role == "monolith":
                self.plugin_manager.seed_bundled()
        self.plugin_manager.load_installed(install_deps=self.role == "monolith")

        import time  # noqa: PLC0415

        self._started_at = int(time.time())

        if self.canonical_configuration is None and should_defer_control_plane_db(
            config, self.paths
        ):
            self._started = True
            self._emit_wizard_password(user_count=0)
            logger.info("control-plane database deferred until setup wizard chooses a backend")
            return

        db = open_database(config, self.paths)
        if self.canonical_configuration is not None:
            self._canonical_boot_cleanup.callback(db.close)
            self._canonical_boot_cleanup.push_async_callback(self.management_io.drain)
        if self.role == "worker":
            from octop.infra.execution.roles import require_initialized

            require_initialized(db)
        else:
            run_migrations(db)
        self.services = build_shared_services(db=db, paths=self.paths, config=config)
        _backfill_baseline_permissions(self.services)
        if self.canonical_configuration is not None:
            self.canonical = self.canonical_configuration.build(self.services)
            self.execution = self.canonical.execution
            self._managed_backend = self.canonical.backend
        # Canonical mode does not expose the standalone resource-market API.
        if self.role != "worker" and self.canonical_configuration is None:
            from octop.infra.market.packaged_skills import seed_startup_market
            from octop.infra.utils.asyncio import offload

            await offload(seed_startup_market, self.services)
        if self.role == "monolith" and self.services.execution_repo.mode() == "distributed-v1":
            db.close()
            raise ValueError(
                "this database uses web/worker roles; stop the old monolith before cutover"
            )
        if self.role == "worker":
            from docker.client import DockerClient

            from octop.infra.backend.isolation import require_sandbox_memory_limits
            from octop.infra.execution.profiles import profile
            from octop.infra.execution.service import ExecutionService
            from octop.infra.execution.stop_verifier import worker_identity

            node = os.environ.get("MOSSWORK_NODE_ID", "")
            incarnation = os.environ.get("MOSSWORK_NODE_INCARNATION", "")

            def inspect_identity() -> tuple[str, str]:
                with closing(DockerClient.from_env(timeout=5)) as client:
                    require_sandbox_memory_limits(client)
                    return worker_identity(
                        client,
                        os.environ.get("MOSSWORK_CONTAINER_ID") or os.environ.get("HOSTNAME", ""),
                        node,
                        incarnation,
                    )

            container_id, incarnation = await self.management_io.run(inspect_identity)

            self.execution = ExecutionService(
                self.services.execution_repo,
                node=node,
                incarnation=incarnation,
                role="worker",
                conninfo=config.database.postgresql_conninfo(),
                container_id=container_id,
                capacity=profile().running,
            )
            control_url = os.environ.get("MOSSWORK_CONTROL_URL")
            placed = self.services.settings_repo.get("execution.placement_cutoff") is not None
            if placed != bool(control_url):
                raise ValueError("worker control channel must match the initialized placement mode")
            if control_url:
                from octop.infra.execution.node_channel import NodeChannel

                self.execution.node_channel = NodeChannel(control_url, node, incarnation)
            else:
                await self.execution.io.run(
                    self.execution.repo.register,
                    node,
                    incarnation,
                    "worker",
                    container_id=container_id,
                    ttl=300,
                )
            from octop.infra.execution.shards import RuntimeShards

            self.runtime_shards = RuntimeShards(self)
            if not control_url and self.runtime_shards.primary:
                await self.execution.io.run(
                    self.execution.repo.reserve_runtime_host,
                    self.execution.node,
                    self.execution.incarnation,
                )
            if not control_url:
                await self.execution.start_lease()
            from octop.infra.backend.isolation import configure_execution_tracking

            configure_execution_tracking(
                self.execution.repo, self.execution.node, self.execution.incarnation
            )
        from octop.infra.auth.captcha import boot_from_services  # noqa: PLC0415

        if self.canonical_configuration is None:
            boot_from_services(self.services.settings_repo, self.services.secret_repo)
            if self.role == "worker":
                if self.services.secret_repo.get("jwt") is None:
                    raise ValueError("JWT secret missing; run the one-time init role")
            else:
                self._ensure_jwt_secret()
        else:
            assert self._managed_backend is not None
            self._canonical_boot_cleanup.push_async_callback(self._managed_backend.aclose)
        await self._boot_runtime(config)
        self._started = True
        assert self.user_manager is not None
        if self.canonical_configuration is None:
            self._emit_wizard_password(user_count=self.user_manager.count())
        else:
            self._canonical_boot_cleanup.pop_all()  # Runtime shutdown now owns these resources.

    async def bind_control_plane(self) -> None:
        """Open the configured control-plane DB and boot runtime (first-run wizard).

        Idempotent when already bound: no-op. Call after persisting ``database``
        into ``config.json``. Does not rebind an existing live pool — use
        ``rebind_control_plane`` only when swapping while ``user_count == 0``.
        """
        if self.canonical_configuration is not None:
            raise ValueError("Canonical storage cannot be initialized through local setup")
        if self.database_bound:
            return
        config = load_config(self.paths.config)
        self.config = config
        db = open_database(config, self.paths)
        try:
            run_migrations(db)
        except Exception:
            db.close()
            raise
        self.services = build_shared_services(db=db, paths=self.paths, config=config)
        _backfill_baseline_permissions(self.services)
        if self.role != "worker":
            from octop.infra.market.packaged_skills import seed_startup_market
            from octop.infra.utils.asyncio import offload

            await offload(seed_startup_market, self.services)
        from octop.infra.auth.captcha import boot_from_services  # noqa: PLC0415

        boot_from_services(self.services.settings_repo, self.services.secret_repo)
        self._ensure_jwt_secret()
        await self._boot_runtime(config)
        logger.info(
            "control-plane database bound driver=%s",
            config.database.driver,
        )

    async def _boot_runtime(self, config: MossworkConfig) -> None:
        assert self.services is not None
        assert self.expert_catalog is not None
        assert self.plugin_manager is not None

        from octop.infra.utils.browser_media import (  # noqa: PLC0415
            configure_browser_idle_timeout,
        )

        configure_browser_idle_timeout(config.browser_idle_timeout_minutes)

        registry = AgentManager(
            repos=self.services.repos,
            paths=self.paths,
            config=config,
            expert_catalog=self.expert_catalog,
            plugin_manager=self.plugin_manager,
            managed_backend=self._managed_backend,
        )
        registry.runtime_shards = self.runtime_shards

        from octop.infra.history.trajectory.live import TrajectoryLiveBus  # noqa: PLC0415
        from octop.infra.history.trajectory.service import TrajectoryService  # noqa: PLC0415
        from octop.infra.history.trajectory.store import TrajectoryStore  # noqa: PLC0415

        history_archive = None
        trajectory_store = TrajectoryStore(self.services.trajectory_event_repo)
        archive_path = self.paths.root / "history_v2.sqlite"
        if (
            config.history_v2_enabled
            or archive_path.exists()
            or archive_path.with_suffix(".required").exists()
        ):
            from octop.infra.history.service import HistoryArchive  # noqa: PLC0415
            from octop.infra.history.store import HistoryStore  # noqa: PLC0415
            from octop.infra.history.trajectory_compat import (
                ArchiveTrajectoryStore,  # noqa: PLC0415
            )

            identity = str(config.database.resolve_sqlite_path(self.paths.root).resolve())
            if not config.database.is_sqlite:
                raise ValueError("Versioned history currently requires the SQLite control plane")
            history_archive = HistoryArchive(
                HistoryStore(archive_path, identity=identity),
                self.services.thread_message_repo,
                self.services.trajectory_event_repo,
                enabled=config.history_v2_enabled,
            )
            trajectory_store = ArchiveTrajectoryStore(history_archive)
        trajectory_service = TrajectoryService(
            trajectory_store,
            TrajectoryLiveBus(),
        )

        gateway = Gateway(
            agent_manager=registry,
            repos=self.services.repos,
            trajectory_service=trajectory_service,
            history_archive=history_archive,
        )
        if self.canonical_configuration is not None:
            self._canonical_boot_cleanup.push_async_callback(gateway.shutdown)
        if self.role == "worker" or self.canonical_configuration is not None:
            await gateway.boot(defer_channels=True)
        else:
            await gateway.boot()

        from octop import __version__  # noqa: PLC0415

        started_at = self._started_at
        if started_at is None:
            import time  # noqa: PLC0415

            started_at = int(time.time())
        gateway.set_slash_meta(version=__version__, started_at=started_at)
        self._started_at = started_at

        from octop.infra.cron.delivery import CronDeliveryService  # noqa: PLC0415

        cron_delivery = CronDeliveryService(
            gateway=gateway,
            agent_manager=registry,
            repos=self.services.repos,
        )
        central = self.role == "worker" and self.execution.node_channel is not None
        local_maintenance = not central and (
            self.runtime_shards is None or self.runtime_shards.primary
        )
        cron_mgr = CronManager(
            gateway=gateway,
            delivery_service=cron_delivery,
            repos=self.services.repos,
            timezone=config.default_timezone,
            schedules_enabled=not central,
        )
        if self.canonical_configuration is not None:
            self._canonical_boot_cleanup.push_async_callback(cron_mgr.shutdown)
        if self.runtime_shards is not None:
            cron_mgr.owns_user = self.runtime_shards.owns_user
            gateway.owns_user = self.runtime_shards.owns_user
        if self.role == "worker" or self.canonical_configuration is not None:
            await cron_mgr.boot(paused=True)
        else:
            await cron_mgr.boot()

        from octop.infra.setup.tls.renewal import install_auto_renewal_job

        if local_maintenance:
            install_auto_renewal_job(cron_mgr, paths=self.paths)

        from octop.infra.backup.auto import install_auto_backup_job

        if local_maintenance:
            install_auto_backup_job(cron_mgr, server=self)
            from octop.infra.credits.schedule import install_credit_expiry_job

            install_credit_expiry_job(cron_mgr, server=self)

        registry.set_cron_manager(cron_mgr)
        registry.set_credential_broker(self.credential_broker)
        registry.set_team_processor(gateway.processor.teams)
        hitl_session_store = gateway.processor.hitl_coordinator.session_policies
        hitl_session_store.replace_repo(self.services.repos.thread_repo)
        registry.set_hitl_session_store(hitl_session_store)

        care_service = ProactiveCareService(
            gateway=gateway,
            care_push_repo=self.services.repos.care_push_repo,
            agent_manager=registry,
            timezone=config.default_timezone,
        )
        proactive_scheduler = ProactiveCareScheduler(
            care_service=care_service,
            config_repo=self.services.repos.proactive_care_config_repo,
            session_repo=self.services.repos.session_repo,
            agent_repo=self.services.repos.agent_repo,
            user_repo=self.services.repos.user_repo,
            default_timezone=config.default_timezone,
        )
        registry.set_proactive_scheduler(proactive_scheduler)
        if central:
            proactive_scheduler.suspend()
        if self.runtime_shards is not None:
            proactive_scheduler.owns_user = self.runtime_shards.owns_user

        if self.role == "worker":
            await registry.boot(lazy=True)
        else:
            await registry.boot()
        await gateway.refresh_media_backends()

        user_mgr = UserManager(self.services)
        if self.canonical_configuration is not None:
            self._canonical_boot_cleanup.push_async_callback(user_mgr.shutdown_all)
        await user_mgr.boot()
        if self.role == "monolith" and self.canonical_configuration is None:
            await proactive_scheduler.start_all()

        from octop.infra.auth.tokens import sign_token
        from octop.infra.bridge.manager import BridgeManager, public_base_url_from_config

        services = self.services
        if services is None:
            raise RuntimeError("shared services not ready for bridge")

        def _sign_user_token(user: Any) -> str:
            if self.canonical_configuration is not None:
                raise ValueError("Local bridge credentials are unavailable in canonical mode")
            secret = services.secret_repo.get("jwt")
            if secret is None:
                raise RuntimeError("jwt secret missing")
            ttl = services.config.access_token_ttl_seconds
            return sign_token(
                secret,
                sub=int(user.id),
                uname=str(user.username),
                role=str(user.role),
                ttl_seconds=ttl,
            )

        advertise = public_base_url_from_config(config.bind_host, config.port)
        bridge_mgr = BridgeManager(
            bridge_repo=services.bridge_connection_repo,
            secret_repo=services.secret_repo,
            user_repo=services.user_repo,
            advertise_base_url=advertise,
            token_signer=_sign_user_token,
        )
        if self.runtime_shards is not None:
            bridge_mgr.owns_user = self.runtime_shards.owns_user

        self.app_runtime = AppRuntime(
            agent_registry=registry,
            gateway=gateway,
            cron_manager=cron_mgr,
            user_manager=user_mgr,
            proactive_scheduler=proactive_scheduler,
            trajectory_service=trajectory_service,
            history_archive=history_archive,
            bridge_manager=bridge_mgr,
        )
        from octop.infra.knowledge.jobs import resume_pending_index_jobs  # noqa: PLC0415

        if local_maintenance:
            resume_pending_index_jobs(self.services)
        from octop.infra.communication.bridge import CommunicationBridge

        self.communication = CommunicationBridge(self.services)
        if self.canonical_configuration is None:
            await self.communication.start(background=local_maintenance)
        from octop.infra.users.employee_resources import EmployeeResources

        self.employee_resources = EmployeeResources(self)
        if local_maintenance:
            await self.employee_resources.recover_temporary_files()
        registry.employee_resources = self.employee_resources
        if self.role == "worker":
            from octop.infra.backend.isolation import isolation_enabled
            from octop.infra.users.source_publication import SourcePublication

            if not isolation_enabled():
                raise ValueError("worker role requires Docker workspace isolation")
            self.employee_resources.publication = SourcePublication(
                self.employee_resources,
                executor=(self.execution.node, self.execution.incarnation),
                shared=central,
            )
            if not central and self.runtime_shards.primary:
                await self.employee_resources.publication.start()
        if config.device_channel_enabled:
            from octop.infra.devices.manager import DeviceManager

            self.devices = DeviceManager(self.services.device_repo, execution=self.execution)
            registry.device_manager = self.devices

        if self.role == "worker" or self.canonical_configuration is not None:
            from octop.infra.execution.gateway import GatewayExecution

            adapter = GatewayExecution(self, self.execution)
            gateway.processor.execution = adapter
            registry.execution = adapter
            if self.canonical_configuration is not None:
                self._canonical_boot_cleanup.push_async_callback(self.execution.close, grace=0)
            if central:
                await self.execution.start_lease()
                await self.employee_resources.recover_temporary_files()
                await self.employee_resources.publication.start()
            await self.execution.start()
        if self.role == "worker":
            await gateway.reload_channels_from_db()
            if not central:
                cron_mgr.resume()
                await proactive_scheduler.start_all()
            await self.runtime_shards.start()
            if central:
                await registry.publish_existing_team_directory()

        # Resume Bridge links that opted into auto-reconnect (best-effort).
        async def _resume_bridges() -> None:
            with suppress(Exception):
                await bridge_mgr.resume_auto_connections()

        if self.canonical_configuration is None:
            asyncio.create_task(_resume_bridges(), name="bridge-auto-resume")

    def _emit_wizard_password(self, *, user_count: int) -> None:
        config = self.config
        if config is None:
            return
        wizard_home = Path.home()
        if config.require_setup_password:
            try:
                new_pw = _wizard_pw.boot_self_heal(wizard_home, user_count=user_count)
            except OSError as err:
                logger.warning("wizard self-heal failed: %s", err)
                new_pw = None
        else:
            new_pw = None
        if new_pw is not None:
            banner = (
                "\n\033[33m"
                "╔══════════════════════════════════════════════════════════╗\n"
                "║  mosswork first-run wizard password (one-time use):          ║\n"
                f"║  {new_pw:<54}  ║\n"
                "║  Open the dashboard and paste it into the setup wizard.  ║\n"
                "║  File: ~/mosswork-login.txt                                   ║\n"
                "╚══════════════════════════════════════════════════════════╝"
                "\033[0m\n"
            )
            print(banner, flush=True)
            logger.info(
                "wizard password generated; file=%s",
                wizard_home / WIZARD_FILE_NAME,
            )

    async def stop(self) -> None:
        if not self._started:
            return
        try:
            if self.runtime_shards is not None:
                await self.runtime_shards.close()
            if self.execution is not None:
                await self.execution.close()
            if self.employee_resources is not None:
                await self.employee_resources.drain()
            await self.management_io.drain()
            from octop.infra.connectors.gateway import agently_auth

            await agently_auth.close()
            if self.devices is not None:
                await self.devices.stop()
                self.devices = None
            if self.communication is not None:
                await self.communication.stop()
                self.communication = None
            if self.app_runtime is not None:
                rt = self.app_runtime
                await rt.proactive_scheduler.shutdown()
                await rt.cron_manager.shutdown()
                await rt.gateway.shutdown()
                await rt.agent_registry.shutdown()
                await rt.user_manager.shutdown_all()
                if rt.history_archive is not None:
                    rt.history_archive.store.close()
            from octop.infra.backend.browse import dispose_all_browse_sessions
            from octop.infra.browser.control import close_profile_controls

            dispose_all_browse_sessions()
            await close_profile_controls(self.paths.root)
        finally:
            if self.role == "worker":
                from octop.infra.backend.isolation import clear_execution_tracking

                clear_execution_tracking()
            if self.services is not None:
                self.services.db.close()
            self.services = None
            self.app_runtime = None
            self._started = False
            logger.info("moss-server stopped")

    # ----- helpers -----

    def _setup_logging(self) -> None:
        from octop.infra.error_diagnostics import install_error_diagnostics

        if self.role != "monolith":
            logging.basicConfig(level=os.environ.get("MOSSWORK_LOG_LEVEL", "info").upper())
            logging.getLogger("httpx").setLevel(logging.WARNING)
            logging.getLogger("httpcore").setLevel(logging.WARNING)
        install_error_diagnostics()
        log_dir = self.paths.logs_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.paths.log

        # Migrate the legacy single-file log (~/.mosswork/mosswork.log) into the new logs dir.
        legacy = self.paths.root / "mosswork.log"
        if legacy.exists() and not log_path.exists():
            with suppress(OSError):
                legacy.replace(log_path)

        retention_days = _parse_log_retention_days()
        max_bytes = _parse_log_max_bytes()
        compress_rotated = _parse_log_compress()
        handler = _build_log_handler(
            log_path,
            retention_days,
            max_bytes=max_bytes,
            compress_rotated=compress_rotated,
        )
        _purge_stale_logs(log_dir, retention_days)
        # Catch up: gzip older plains, leave the newest rotated file plain (delaycompress).
        delaycompress_rotated_logs(log_dir, enabled=compress_rotated)

        root = logging.getLogger()
        _attach_log_handler(root, handler)
        # Persist framework (uvicorn) request/error logs into the same file too.
        for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
            _attach_log_handler(logging.getLogger(name), handler)

        level = os.environ.get("MOSSWORK_LOG_LEVEL", "info").upper()
        root.setLevel(getattr(logging, level, logging.INFO))
        if root.level > logging.DEBUG:
            # httpx logs full request URLs at INFO, leaking query-string
            # secrets (OAuth access_token, corpsecret) into the log file.
            logging.getLogger("httpx").setLevel(logging.WARNING)
            logging.getLogger("httpcore").setLevel(logging.WARNING)

    def _ensure_jwt_secret(self) -> None:
        assert self.services is not None
        self.services.secret_repo.get_or_create("jwt", lambda: os.urandom(32))
