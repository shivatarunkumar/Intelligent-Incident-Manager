import { useQuery } from "@tanstack/react-query";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { fetchText } from "../api/client";

export function MarkdownView({ text }: { text: string }) {
  return (
    <div className="markdown">
      <Markdown remarkPlugins={[remarkGfm]}>{text}</Markdown>
    </div>
  );
}

/** Loads one of the incident's files (change.md, trace.md, ...) and renders it. */
export function IncidentMarkdown({ incidentId, name }: { incidentId: string; name: string }) {
  const { data, error, isLoading } = useQuery({
    queryKey: ["file", incidentId, name],
    queryFn: () => fetchText(incidentId, name),
  });
  if (isLoading) return <p className="muted">Loading {name}…</p>;
  if (error) return <p className="muted">{name}: {(error as Error).message}</p>;
  return <MarkdownView text={data ?? ""} />;
}
