import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { WorkspaceEditor } from "../components/editor/WorkspaceEditor";
import { ChatTimeline } from "../components/chat/ChatTimeline";
import { TaskPlanTimeline } from "../components/plan/TaskPlanTimeline";
import App from "../App";

describe("Workspace UI components", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    window.history.pushState({}, "", "/");
  });

  it("locks WorkspaceEditor into read-only mode during active runs", () => {
    const onSave = vi.fn().mockResolvedValue(true);
    render(
      <WorkspaceEditor
        openTabs={[
          {
            path: "main.py",
            name: "main.py",
            content: "print('hi')\n",
            savedContent: "print('hi')\n",
            isLoading: false,
            isSaving: false,
          },
        ]}
        activeTabPath="main.py"
        isRunActive={true}
        onSelectTab={() => {}}
        onCloseTab={() => {}}
        onChangeContent={() => {}}
        onSaveFile={onSave}
      />
    );

    const textarea = screen.getByLabelText("Code editor for main.py") as HTMLTextAreaElement;
    expect(textarea.readOnly).toBe(true);
    expect(screen.getByText(/Read-only during active run/i)).toBeTruthy();
    const saveButton = screen.getByRole("button", { name: /save/i }) as HTMLButtonElement;
    expect(saveButton.disabled).toBe(true);
  });

  it("renders conversational timeline with high-level tool cards and zero terminal UI", () => {
    render(
      <div>
        <TaskPlanTimeline
          revision={2}
          steps={[
            { id: 1, description: "Inspect dataset", status: "completed" },
            { id: 2, description: "Generate summary", status: "executing" },
          ]}
        />
        <ChatTimeline
          messages={[
            {
              id: "m1",
              chat_id: "c1",
              run_id: "r1",
              turn_index: null,
              seq: 0,
              role: "user",
              content: "Analyze sales.csv",
              created_at: "2026-12-08T00:00:00Z",
            },
          ]}
          toolCards={[
            {
              id: "tc1",
              tool: "read_file",
              summary: "Read sales.csv (120 lines)",
              status: "completed",
              exitCode: null,
              startedAt: "2026-12-08T00:00:01Z",
            },
          ]}
          activeTurnMap={{
            0: {
              turnIndex: 0,
              attempt: 1,
              text: "I have inspected `sales.csv`.",
              completed: false,
            },
          }}
          runStatus="executing"
          statusMessage="Generating summary"
          lastError={null}
        />
      </div>
    );

    expect(screen.getByText("Inspect dataset")).toBeTruthy();
    expect(screen.getByText("Generate summary")).toBeTruthy();
    expect(screen.getByText("1/2 done")).toBeTruthy();
    expect(screen.getByText("read_file")).toBeTruthy();
    expect(screen.getByText("Read sales.csv (120 lines)")).toBeTruthy();
    expect(screen.getByText(/I have inspected/)).toBeTruthy();
    expect(screen.queryByRole("textbox", { name: /terminal/i })).toBeNull();
  });

  it("preserves the landing page and allows switching to the Spark workspace", () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(JSON.stringify([]), { status: 200 }))
    );

    render(<App />);
    expect(
      screen.getByText(/The AI agent that works while your laptop is closed/i)
    ).toBeTruthy();

    const openButtons = screen.getAllByRole("button", { name: /Open Workspace/i });
    fireEvent.click(openButtons[0]);

    expect(screen.getByText(/Chats \(1:1 WS\)/i)).toBeTruthy();
  });

  it("renders base64 image files as an img preview in WorkspaceEditor instead of gibberish text", () => {
    const samplePngBase64 =
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
    render(
      <WorkspaceEditor
        openTabs={[
          {
            path: "charts/temperature.png",
            name: "temperature.png",
            content: samplePngBase64,
            savedContent: samplePngBase64,
            mimeType: "image/png",
            encoding: "base64",
            isLoading: false,
            isSaving: false,
          },
        ]}
        activeTabPath="charts/temperature.png"
        isRunActive={false}
        onSelectTab={() => {}}
        onCloseTab={() => {}}
        onChangeContent={() => {}}
        onSaveFile={vi.fn().mockResolvedValue(true)}
      />
    );

    const img = screen.getByRole("img", { name: "temperature.png" }) as HTMLImageElement;
    expect(img.src).toBe(`data:image/png;base64,${samplePngBase64}`);
    expect(screen.queryByLabelText(/Code editor for/i)).toBeNull();
    expect(screen.getByText("IMAGE PREVIEW")).toBeTruthy();
  });

  it("renders base64 PDF files in an embedded PDF viewer instead of raw PDF syntax", () => {
    const samplePdfBase64 = btoa("%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n");
    render(
      <WorkspaceEditor
        openTabs={[
          {
            path: "docs/questions.pdf",
            name: "questions.pdf",
            content: samplePdfBase64,
            savedContent: samplePdfBase64,
            mimeType: "application/pdf",
            encoding: "base64",
            isLoading: false,
            isSaving: false,
          },
        ]}
        activeTabPath="docs/questions.pdf"
        isRunActive={false}
        onSelectTab={() => {}}
        onCloseTab={() => {}}
        onChangeContent={() => {}}
        onSaveFile={vi.fn().mockResolvedValue(true)}
      />
    );

    const frame = screen.getByTitle("questions.pdf") as HTMLIFrameElement;
    expect(frame.tagName.toLowerCase()).toBe("iframe");
    expect(frame.getAttribute("src")).toBeTruthy();
    expect(screen.queryByLabelText(/Code editor for/i)).toBeNull();
    expect(screen.getByText("PDF PREVIEW")).toBeTruthy();
    expect(screen.getByText("application/pdf")).toBeTruthy();
  });
});
