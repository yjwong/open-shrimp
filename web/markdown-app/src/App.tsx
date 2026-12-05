import React, { Component, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeHighlight from "rehype-highlight";
import "highlight.js/styles/github-dark.min.css";
import { initTelegram, getAuthHeader } from "./telegram";
import { injectStyles } from "./styles";
import { submitReview } from "./api";
import CodeBlock from "./components/CodeBlock";
import CommentableBlock from "./components/CommentableBlock";
import ReviewToolbar from "./components/ReviewToolbar";
import SubmitDialog from "./components/SubmitDialog";
import { ReviewProvider, useReview } from "./context/ReviewContext";
import type { DocumentData } from "./types";

function wrapBlock(Tag: string) {
  return function WrappedBlock({ node, ...props }: any) {
    const blockIndex = node?.position?.start?.line ?? 0;
    return (
      <CommentableBlock blockIndex={blockIndex}>
        <Tag {...props} />
      </CommentableBlock>
    );
  };
}

/**
 * Resolve a potentially relative image `src` to an absolute filesystem path
 * using the parent directory of the markdown file, then return a proxy URL.
 * External URLs (http/https/data) are returned as-is.
 */
function resolveImageSrc(
  src: string,
  fileDir: string | null,
  authToken: string | undefined,
): string {
  if (!src) return src;
  if (/^https?:\/\/|^data:/i.test(src)) return src;
  if (!fileDir) return src;

  let absolute: string;
  if (src.startsWith("/")) {
    absolute = src;
  } else {
    const parts = (fileDir + "/" + src).split("/");
    const resolved: string[] = [];
    for (const p of parts) {
      if (p === "" || p === ".") continue;
      if (p === ".." && resolved.length > 0) {
        resolved.pop();
      } else if (p !== "..") {
        resolved.push(p);
      }
    }
    absolute = "/" + resolved.join("/");
  }

  const params = new URLSearchParams({ path: absolute });
  if (authToken) params.set("token", authToken);
  return `/api/preview/image?${params.toString()}`;
}

function makeImageComponent(fileDir: string | null) {
  // Resolve auth token once per component creation, not per image.
  const authToken =
    new URLSearchParams(window.location.search).get("token") ??
    window.Telegram?.WebApp?.initData ??
    undefined;

  return function ProxiedImage({ node, ...props }: any) {
    const src = resolveImageSrc(props.src ?? "", fileDir, authToken);
    return <img {...props} src={src} />;
  };
}

class ErrorBoundary extends Component<
  { children: React.ReactNode },
  { error: Error | null }
> {
  state = { error: null as Error | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    if (this.state.error) {
      return (
        <div className="loading error">
          <strong>Render error:</strong> {this.state.error.message}
          <pre style={{ fontSize: "0.75em", whiteSpace: "pre-wrap", marginTop: 8 }}>
            {this.state.error.stack}
          </pre>
        </div>
      );
    }
    return this.props.children;
  }
}

export default function App() {
  return (
    <ErrorBoundary>
      <ReviewProvider>
        <AppInner />
      </ReviewProvider>
    </ErrorBoundary>
  );
}

function AppInner() {
  const { reviewMode, comments, clearComments } = useReview();
  const [data, setData] = useState<DocumentData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showSubmitDialog, setShowSubmitDialog] = useState(false);

  const params = new URLSearchParams(window.location.search);
  const filePath = params.get("path");
  const contentId = params.get("content_id");
  // A quiet turn's steps quote tool output, so they open read-only: no
  // review whose quoted blocks would travel back into an agent prompt.
  const stepsId = params.get("steps_id");
  const chatId = Number(params.get("chat_id"));
  const threadIdParam = params.get("thread_id");
  const threadId = threadIdParam ? Number(threadIdParam) : null;

  useEffect(() => {
    initTelegram();
    injectStyles();

    let url: string;
    if (stepsId) {
      url = `/api/preview/steps/${encodeURIComponent(stepsId)}`;
    } else if (contentId) {
      url = `/api/preview/content/${encodeURIComponent(contentId)}`;
    } else if (filePath) {
      url = `/api/preview/read?path=${encodeURIComponent(filePath)}`;
    } else {
      setError("No path, content_id or steps_id provided.");
      return;
    }

    fetch(url, { headers: getAuthHeader() })
      .then(async (resp) => {
        if (!resp.ok) {
          const text = await resp.text();
          setError(`Error (${resp.status}): ${text}`);
          return;
        }
        const json = await resp.json();
        setData(json);
        document.title = json.filename;
      })
      .catch((e) => setError(`Fatal: ${e}`));
  }, []);

  const handleSubmit = async (keepOpen: boolean) => {
    await submitReview({
      chatId,
      threadId,
      ...(contentId ? { contentId } : { path: filePath! }),
      comments,
    });
    if (keepOpen) {
      clearComments();
      setShowSubmitDialog(false);
    } else {
      window.Telegram?.WebApp?.close();
    }
  };

  const fileDir = data?.path ? data.path.replace(/\/[^/]*$/, "") || "/" : null;
  const ProxiedImage = useMemo(() => makeImageComponent(fileDir), [fileDir]);

  if (error) return <div className="loading error">{error}</div>;
  if (!data) return <div className="loading">Loading preview...</div>;

  return (
    <>
      <div id="content">
        <ReactMarkdown
          remarkPlugins={[remarkGfm]}
          rehypePlugins={[[rehypeHighlight, { ignoreMissing: true }]]}
          components={{
            code: CodeBlock,
            img: ProxiedImage,
            p: wrapBlock("p"),
            h1: wrapBlock("h1"),
            h2: wrapBlock("h2"),
            h3: wrapBlock("h3"),
            h4: wrapBlock("h4"),
            h5: wrapBlock("h5"),
            h6: wrapBlock("h6"),
            li: wrapBlock("li"),
            table: wrapBlock("table"),
          }}
        >
          {data.content}
        </ReactMarkdown>
      </div>
      <ReviewToolbar
        onSubmit={() => setShowSubmitDialog(true)}
        copyContent={!reviewMode ? data.content : undefined}
        readOnly={stepsId !== null}
      />
      {showSubmitDialog && (
        <SubmitDialog
          comments={comments}
          onConfirm={handleSubmit}
          onCancel={() => setShowSubmitDialog(false)}
        />
      )}
    </>
  );
}
