import { renderHook, act } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { useChatSessionActions } from "./useChatSessionActions";
import { mossworkThreadsApi } from "../../../api/modules/mossworkThreads";
import { CurrentUserProvider } from "../../../hooks/useCurrentUser";
import type { MossworkUser } from "../../../api/modules/auth";
import {
  appendUserMessage,
  getSnapshot,
  removeSession,
  type ChatMessage,
} from "./chatStore";
import { EMPTY_CHAT_SESSION_KEY } from "../constants";

const navigateMock = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>(
    "react-router-dom",
  );
  return { ...actual, useNavigate: () => navigateMock };
});

vi.mock("../../../api/modules/mossworkThreads", () => ({
  mossworkThreadsApi: {
    rebind: vi.fn().mockResolvedValue({}),
    list: vi.fn().mockResolvedValue([]),
  },
}));

function wrapper({ children }: { children: ReactNode }) {
  return <MemoryRouter>{children}</MemoryRouter>;
}

const THREAD = "thr_leaving";

function makeMessage(id: string): ChatMessage {
  return { id, role: "user", content: `message ${id}`, timestamp: Date.now() };
}

function renderActions(deleteSession = vi.fn().mockResolvedValue(true)) {
  return renderHook(
    () =>
      useChatSessionActions({
        resolvedAgentId: "agent-a",
        activeThreadId: THREAD,
        sessions: [],
        isMobile: false,
        setActiveAgent: vi.fn(),
        setSidebarOpen: vi.fn(),
        setSelectedModel: vi.fn(),
        setHasBrowserTool: vi.fn(),
        deleteSession,
        clearMessages: vi.fn(),
        resetNavForAgentSwitch: vi.fn(),
        markInitialNavDone: vi.fn(),
      }),
    { wrapper },
  );
}

describe("navigateToAgent", () => {
  afterEach(() => {
    removeSession(THREAD);
    removeSession(EMPTY_CHAT_SESSION_KEY);
    vi.clearAllMocks();
  });

  it("clears the new-chat view without wiping the thread being left", async () => {
    appendUserMessage(THREAD, makeMessage("m1"));
    appendUserMessage(EMPTY_CHAT_SESSION_KEY, makeMessage("draft"));

    const { result } = renderActions();
    await act(async () => {
      result.current.navigateToAgent("agent-b");
    });

    expect(getSnapshot(THREAD).messages).toHaveLength(1);
    expect(getSnapshot(EMPTY_CHAT_SESSION_KEY).messages).toHaveLength(0);
  });

  it("returns a failed deletion without navigating away or clearing history", async () => {
    appendUserMessage(THREAD, makeMessage("retained"));
    const { result } = renderActions(vi.fn().mockResolvedValue(false));
    let deleted: boolean | undefined;
    await act(async () => {
      deleted = await result.current.handleDeleteSession(THREAD);
    });
    expect(deleted).toBe(false);
    expect(navigateMock).not.toHaveBeenCalled();
    expect(getSnapshot(THREAD).messages).toHaveLength(1);
  });

  it("selects another session for an event account without rebinding", () => {
    const user = {
      id: 7,
      username: "guest",
      role: "external_event_user",
      display_name: null,
      locale: "zh",
    } satisfies MossworkUser;
    const { result } = renderHook(
      () =>
        useChatSessionActions({
          resolvedAgentId: "agent-a",
          activeThreadId: THREAD,
          sessions: [],
          isMobile: false,
          setActiveAgent: vi.fn(),
          setSidebarOpen: vi.fn(),
          setSelectedModel: vi.fn(),
          setHasBrowserTool: vi.fn(),
          deleteSession: vi.fn(),
          clearMessages: vi.fn(),
          resetNavForAgentSwitch: vi.fn(),
          markInitialNavDone: vi.fn(),
        }),
      {
        wrapper: ({ children }) => (
          <CurrentUserProvider user={user} setUser={() => undefined}>
            <MemoryRouter>{children}</MemoryRouter>
          </CurrentUserProvider>
        ),
      },
    );
    act(() => {
      result.current.handleSelectSession("thr_other");
    });
    expect(navigateMock).toHaveBeenCalledWith("/chat/agent-a/thr_other");
    expect(mossworkThreadsApi.rebind).not.toHaveBeenCalled();
  });
});
