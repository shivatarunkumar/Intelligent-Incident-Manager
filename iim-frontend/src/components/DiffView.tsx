/** Read-only view of a git-style unified diff: one block per file, added/removed lines coloured, line numbers. */

interface Line {
  kind: "add" | "del" | "ctx" | "hunk" | "note";
  text: string;
  oldNo?: number;
  newNo?: number;
}

interface FileDiff {
  path: string;
  isNew: boolean;
  lines: Line[];
  added: number;
  removed: number;
}

export function parseDiff(diff: string): FileDiff[] {
  const files: FileDiff[] = [];
  let file: FileDiff | null = null;
  let oldNo = 0;
  let newNo = 0;
  for (const raw of diff.split("\n")) {
    if (raw.startsWith("diff --git ")) {
      file = { path: raw.split(" b/").pop() ?? raw, isNew: false, lines: [], added: 0, removed: 0 };
      files.push(file);
    } else if (!file) {
      continue;
    } else if (raw.startsWith("new file mode")) {
      file.isNew = true;
    } else if (raw.startsWith("--- ") || raw.startsWith("+++ ")) {
      continue;
    } else if (raw.startsWith("@@")) {
      const m = /@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(raw);
      oldNo = m ? Number(m[1]) : 0;
      newNo = m ? Number(m[2]) : 0;
      file.lines.push({ kind: "hunk", text: raw });
    } else if (raw.startsWith("+")) {
      file.lines.push({ kind: "add", text: raw.slice(1), newNo: newNo++ });
      file.added++;
    } else if (raw.startsWith("-")) {
      file.lines.push({ kind: "del", text: raw.slice(1), oldNo: oldNo++ });
      file.removed++;
    } else if (raw.startsWith("\\")) {
      file.lines.push({ kind: "note", text: raw });
    } else if (raw.startsWith(" ")) {
      file.lines.push({ kind: "ctx", text: raw.slice(1), oldNo: oldNo++, newNo: newNo++ });
    }
  }
  return files;
}

export function DiffView({ diff }: { diff: string }) {
  const files = parseDiff(diff);
  return (
    <div className="diff">
      {files.map((f) => (
        <div key={f.path} className="diff-file">
          <div className="diff-head">
            <code>{f.path}</code>
            {f.isNew && <span className="badge accent">new file</span>}
            <span className="diff-stat"><span className="plus">+{f.added}</span> <span className="minus">−{f.removed}</span></span>
          </div>
          <table className="diff-body">
            <tbody>
              {f.lines.map((l, i) => (
                <tr key={i} className={`dl ${l.kind}`}>
                  <td className="no">{l.oldNo ?? ""}</td>
                  <td className="no">{l.newNo ?? ""}</td>
                  <td className="sign">{l.kind === "add" ? "+" : l.kind === "del" ? "−" : ""}</td>
                  <td className="code"><pre>{l.text || " "}</pre></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
    </div>
  );
}
