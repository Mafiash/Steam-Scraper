import { Fragment, ReactNode } from "react";

/**
 * Minimal Markdown renderer for assistant replies: paragraphs, headings, bullet and
 * numbered lists (one nesting level), tables, fenced code, **bold**, *italic*,
 * `code` and [links](https://...). Builds React elements only - never sets raw HTML -
 * so nothing in a reply (model output, or game names from the data) can inject markup.
 */

const INLINE = /(`[^`]+`)|(\*\*(.+?)\*\*)|(\[([^\]]+)\]\((https?:\/\/[^\s)]+)\))|(\*(?![*\s])((?:\*\*[^*]+\*\*|[^*])+)\*)/;

function renderInline(text: string, keyPrefix = "i"): ReactNode[] {
  const nodes: ReactNode[] = [];
  let rest = text;
  let index = 0;
  while (rest) {
    const match = INLINE.exec(rest);
    if (!match) {
      nodes.push(rest);
      break;
    }
    if (match.index > 0) nodes.push(rest.slice(0, match.index));
    const key = `${keyPrefix}-${index++}`;
    if (match[1]) {
      nodes.push(<code key={key}>{match[1].slice(1, -1)}</code>);
    } else if (match[2]) {
      nodes.push(<strong key={key}>{renderInline(match[3], key)}</strong>);
    } else if (match[4]) {
      nodes.push(
        <a key={key} href={match[6]} target="_blank" rel="noopener noreferrer">
          {renderInline(match[5], key)}
        </a>,
      );
    } else if (match[7]) {
      nodes.push(<em key={key}>{renderInline(match[8], key)}</em>);
    }
    rest = rest.slice(match.index + match[0].length);
  }
  return nodes;
}

interface ListItem {
  text: string;
  children: ListItem[];
  childOrdered: boolean;
}

const LIST_LINE = /^(\s*)([-*•]|\d+[.)])\s+(.*)$/;
const TABLE_SEPARATOR = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function splitRow(line: string): string[] {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
}

function renderList(items: ListItem[], ordered: boolean, start: number, key: string): ReactNode {
  const children = items.map((item, i) => (
    <li key={`${key}-${i}`}>
      {renderInline(item.text, `${key}-${i}`)}
      {item.children.length > 0 && renderList(item.children, item.childOrdered, 1, `${key}-${i}-c`)}
    </li>
  ));
  return ordered ? (
    <ol key={key} start={start}>
      {children}
    </ol>
  ) : (
    <ul key={key}>{children}</ul>
  );
}

export default function ChatMarkdown({ text }: { text: string }) {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const key = `b${i}`;

    if (!line.trim()) {
      i++;
      continue;
    }

    if (line.trim().startsWith("```")) {
      const code: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) code.push(lines[i++]);
      i++;
      blocks.push(
        <pre key={key} className="code-block">
          {code.join("\n")}
        </pre>,
      );
      continue;
    }

    if (line.trim().startsWith("|") && i + 1 < lines.length && TABLE_SEPARATOR.test(lines[i + 1])) {
      const header = splitRow(line);
      const body: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith("|")) body.push(splitRow(lines[i++]));
      blocks.push(
        <div key={key} className="table-wrap chat-md-table">
          <table className="data-table">
            <thead>
              <tr>
                {header.map((cell, c) => (
                  <th key={c}>{renderInline(cell, `${key}-h${c}`)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {body.map((row, r) => (
                <tr key={r}>
                  {row.map((cell, c) => (
                    <td key={c}>{renderInline(cell, `${key}-${r}-${c}`)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push(<h4 key={key}>{renderInline(heading[2], key)}</h4>);
      i++;
      continue;
    }

    if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      blocks.push(<hr key={key} />);
      i++;
      continue;
    }

    const first = LIST_LINE.exec(line);
    if (first) {
      const baseIndent = first[1].length;
      const ordered = /\d/.test(first[2]);
      const start = ordered ? parseInt(first[2], 10) : 1;
      const items: ListItem[] = [];
      while (i < lines.length) {
        const current = lines[i];
        if (!current.trim()) {
          // A blank line ends the list unless the next line continues it.
          const next = lines[i + 1];
          if (next !== undefined && LIST_LINE.test(next)) {
            i++;
            continue;
          }
          break;
        }
        const m = LIST_LINE.exec(current);
        if (m && m[1].length <= baseIndent + 1) {
          items.push({ text: m[3], children: [], childOrdered: false });
        } else if (m && items.length) {
          const parent = items[items.length - 1];
          parent.childOrdered = /\d/.test(m[2]);
          parent.children.push({ text: m[3], children: [], childOrdered: false });
        } else if (items.length && /^\s+/.test(current)) {
          // Indented continuation line: belongs to the previous item.
          const parent = items[items.length - 1];
          const target = parent.children.length ? parent.children[parent.children.length - 1] : parent;
          target.text += " " + current.trim();
        } else {
          break;
        }
        i++;
      }
      blocks.push(renderList(items, ordered, start, key));
      continue;
    }

    const paragraph: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !LIST_LINE.test(lines[i]) &&
      !lines[i].trim().startsWith("|") &&
      !lines[i].trim().startsWith("```") &&
      !/^#{1,6}\s/.test(lines[i])
    ) {
      paragraph.push(lines[i++].trim());
    }
    if (paragraph.length === 0) {
      // A line no block rule claimed (e.g. a lone "|"): show it as text.
      paragraph.push(lines[i++].trim());
    }
    blocks.push(
      <p key={key}>
        {paragraph.map((p, n) => (
          <Fragment key={n}>
            {n > 0 && <br />}
            {renderInline(p, `${key}-${n}`)}
          </Fragment>
        ))}
      </p>,
    );
  }

  return <div className="chat-md">{blocks}</div>;
}
