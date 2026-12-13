import asyncio
import hashlib
import os
from types import SimpleNamespace

import pytest
from deepagents.backends.local_shell import LocalShellBackend
from moss_harness.backends.workspace import BackendWorkspace

from octop.config import MossworkConfig
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.repos.source_objects import SourceObjectRepo
from octop.infra.db.repos.source_publication import SourceConflict
from octop.infra.db.services import build_shared_services
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.users.employee_resources import EmployeeResources
from octop.infra.users.expert_access import ExpertAccess
from octop.infra.users.source_publication import SourcePublication
from octop.infra.utils.paths import PathLayout
from tests.integration.test_postgresql_control_plane import _reset_public_schema

pytestmark = pytest.mark.skipif(
    not os.getenv("MOSSWORK_TEST_DATABASE_URL"), reason="dedicated PostgreSQL required"
)


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    db = PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
    try:
        _reset_public_schema(db)
        run_migrations(db)

        def resources(node):
            services = build_shared_services(
                db=db, config=MossworkConfig(), paths=PathLayout(tmp_path / node)
            )
            agents = {}
            registry = SimpleNamespace(
                get_agent=agents.__getitem__, list_skill_summaries=lambda agent: []
            )
            resources = EmployeeResources(
                SimpleNamespace(
                    services=services, app_runtime=SimpleNamespace(agent_registry=registry)
                )
            )
            executor = None if node == "control" else (node, "boot-" + node)
            resources.publication = SourcePublication(resources, executor=executor, shared=True)
            return resources, agents

        yield db, resources
    finally:
        db.close()


async def test_pg_cold_read_of_split_sources_and_cross_node_package_mounts(cluster):
    db, resources = cluster
    first, first_agents = resources("a")
    second, second_agents = resources("b")
    control, _ = resources("control")
    services = first.services
    admin = services.user_repo.create(username="owner", role="admin")
    ExpertAccess(services).configure_source(admin, admin, 0)
    execution = services.execution_repo
    execution.configure_topology({"a": "http://a", "b": "http://b"})
    execution.enable_placements()
    packages = {}
    icon = b"\x89PNG\r\n\x1a\n" + bytes(32)
    for node, service, agents in [("a", first, first_agents), ("b", second, second_agents)]:
        execution.register(node, "boot-" + node, "worker")
        services.agent_repo.create(agent_id=node, user_id=admin, name=node)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) "
                "SELECT agent_id,id,user_id,?,1,'active' FROM agents WHERE agent_id=?",
                (node, node),
            )
        root = service.services.paths.root / "drafts" / node
        root.mkdir(parents=True)
        workspace = BackendWorkspace(
            LocalShellBackend(root_dir=str(root), virtual_mode=False), root
        )
        agents[node] = SimpleNamespace(workspace=workspace)
        await workspace.aupload_many(
            [
                ("SOUL.md", node.encode()),
                ("avatar.png", icon),
                ("skills/local/SKILL.md", b"---\nname: local\n---\n"),
                ("skills/local/attachment.bin", node.encode()),
            ]
        )
        store = SkillPackageStore(
            repo=services.skill_package_repo, root=service.services.paths.skill_packages_dir
        )
        package = store.create(name=node, description="", created_by=str(admin))
        store.write_skill(
            package.id,
            "pack-" + node,
            [("SKILL.md", b"---\nname: skill\n---\n"), ("script.py", node.encode())],
        )
        packages[node] = package.id
    services.agent_repo.update_config("a", skill_package_ids='["' + packages["b"] + '"]')
    one, two = first.publication, second.publication
    await one.refresh()
    assert one.repo.head(admin)["manifest_sha256"] is None
    await two.refresh()
    assert not control.publication.root.exists()
    digest, value = await control.publication.current()
    assert {
        key: definition["files"]["SOUL.md"] for key, definition in value["definitions"].items()
    } == {"a": "a", "b": "b"}
    records = {skill["id"]: skill for skill in value["catalog"]["skills"]}
    for expert in value["catalog"]["experts"]:
        node = expert["agent_id"]
        local = next(records[key] for key in expert["skill_ids"] if key.startswith("workspace:"))
        assert dict(await control.files(local))["attachment.bin"] == node.encode()
        package = records[f"package:{packages[node]}:pack-{node}"]
        assert dict(await control.files(package))["script.py"] == node.encode()
        assert await control.display_avatar(value["definitions"][node]) == (icon, "image/png")
        if node == "a":
            assert f"package:{packages['b']}:pack-b" in expert["skill_ids"]
    with db.connect() as conn:
        assert {
            (row[0], row[1])
            for row in conn.execute("SELECT * FROM source_package_owners").fetchall()
        } == {(package, node) for node, package in packages.items()}

    one.repo.dirty()
    await one.refresh()
    stale = one.shards.plan(admin, one.executor)
    receipts = one.shards.receipts(stale)
    assert set(receipts) == {"a"}
    one.shards.stage(stale, one.executor, receipts["a"])
    with pytest.raises(SourceConflict, match="changed"):
        one.shards.stage(stale, one.executor, "0" * 64)
    with pytest.raises(SourceConflict, match="fenced"):
        one.shards.stage(stale, ("a", "stale-boot"), receipts["a"])
    with db.transaction() as conn:
        conn.execute("UPDATE execution_placements SET version=2 WHERE node_id='a'")
    with pytest.raises(SourceConflict, match="changed"):
        one.shards.stage(stale, one.executor, receipts["a"])
    await two.refresh()
    assert one.repo.head(admin)["manifest_sha256"] == digest
    assert one.repo.head(admin)["published_revision"] != stale["revision"]
    await one.refresh()
    assert one.repo.head(admin)["published_revision"] == stale["revision"]

    one.repo.dirty()
    package_dir = second.services.paths.skill_packages_dir / packages["b"] / "skills"
    package_dir.rename(package_dir.with_name("missing"))
    await one.refresh()
    with pytest.raises(SourceConflict, match="package_missing"):
        await two.refresh()
    assert (await control.publication.current())[0] == digest
    assert one.repo.head(admin)["published_revision"] != one.repo.head(admin)["dirty_revision"]
    package_dir.with_name("missing").rename(package_dir)
    duplicate = first.services.paths.skill_packages_dir / packages["b"] / "skills"
    duplicate.mkdir(parents=True)
    one.repo.dirty()
    with pytest.raises(SourceConflict, match="owner_conflict"):
        await one.refresh()
    assert one.repo.head(admin)["manifest_sha256"] == digest
    for service in (first, second, control):
        await service.drain()


async def test_pg_object_quota_is_atomic_and_replay_preserves_usage(cluster, monkeypatch):
    db, _ = cluster
    repo = SourceObjectRepo(db)
    monkeypatch.setattr(repo, "max_bytes", 5)
    monkeypatch.setattr(repo, "max_count", 2)

    async def put(data):
        await asyncio.to_thread(repo.put, hashlib.sha256(data).hexdigest(), data)

    await asyncio.gather(put(b"ab"), put(b"ab"))
    results = await asyncio.gather(put(b"abc"), put(b"def"), return_exceptions=True)
    assert sum(isinstance(result, OSError) for result in results) == 1
    with db.transaction() as conn:
        conn.execute("UPDATE _schema_version SET version=37")
    run_migrations(db)
    with db.connect() as conn:
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 45
        budget = conn.execute("SELECT used_bytes,object_count FROM source_object_budget").fetchone()
        assert (budget[0], budget[1]) == (5, 2)
        assert conn.execute("SELECT count(*) FROM source_objects").fetchone()[0] == 2
