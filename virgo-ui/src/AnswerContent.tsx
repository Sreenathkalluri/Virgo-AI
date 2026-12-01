import type { ReactNode } from 'react';

const heading = /^(#{1,6})\s+(.+)$/;
const unordered = /^[-*+]\s+/;
const ordered = /^\d+[.)]\s+/;
const tableDivider = /^:?-{3,}:?$/;
const noteMarker = /^>\s*/;

function inline(text: string) {
  return text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`|\*[^*\n]+\*)/).map((part, index) => {
    if (part.startsWith('**') && part.endsWith('**')) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) return <code key={index}>{part.slice(1, -1)}</code>;
    if (part.startsWith('*') && part.endsWith('*') && part.length > 2) return <em key={index}>{part.slice(1, -1)}</em>;
    return part;
  });
}

function cells(line: string) {
  return line.replace(/^\||\|$/g, '').split('|').map(cell => cell.trim());
}

function tableHeader(lines: string[], index: number) {
  const line = lines[index];
  const next = lines[index + 1];
  if (!line?.includes('|') || !next?.includes('|')) return null;
  const labels = cells(line);
  const dividers = cells(next);
  if (labels.length < 2 || labels.length !== dividers.length || !dividers.every(cell => tableDivider.test(cell))) {
    return null;
  }
  return { labels, alignment: dividers.map(cell =>
    cell.endsWith(':') ? cell.startsWith(':') ? 'center' : 'right' : 'left'
  ) };
}

export default function AnswerContent({ text }: { text: string }) {
  const lines = text.split(/\r?\n/).map(line => line.trim());
  const isReadingPage = text.length > 420 || lines.some((line, i) => heading.test(line) || tableHeader(lines, i));
  const blocks: ReactNode[] = [];
  let index = 0;

  while (index < lines.length) {
    const start = index++;
    const line = lines[start];
    if (!line) continue;

    const title = line.match(heading);
    const headers = tableHeader(lines, start);
    const marker = unordered.test(line) ? unordered : ordered.test(line) ? ordered : null;
    if (title) {
      const Heading = title[1].length === 1 ? 'h2' : title[1].length === 2 ? 'h3' : 'h4';
      blocks.push(<Heading key={start}>{inline(title[2])}</Heading>);
    } else if (headers) {
      const rows: string[][] = [];
      index++;
      while (lines[index]?.includes('|')) {
        const row = cells(lines[index]);
        if (row.length !== headers.labels.length) break;
        rows.push(row);
        index++;
      }
      blocks.push(<div className="answer-table" key={start} data-compact={headers.labels.length <= 4} role="region" aria-label="Answer comparison" tabIndex={0}>
        <table role="table">
          <thead role="rowgroup"><tr role="row">{headers.labels.map((cell, column) =>
            <th key={column} scope="col" role="columnheader" data-align={headers.alignment[column]}>{inline(cell)}</th>
          )}</tr></thead>
          <tbody role="rowgroup">{rows.map((row, rowIndex) => <tr key={rowIndex} role="row">{row.map((cell, column) =>
            column === 0 ? <th scope="row" role="rowheader" key={column} data-align={headers.alignment[column]}>{inline(cell)}</th>
              : <td key={column} role="cell" data-align={headers.alignment[column]}>
                {headers.labels.length > 4 && <span className="answer-table-mobile-label" aria-hidden="true">{inline(headers.labels[column])}</span>}
                <span>{inline(cell)}</span>
              </td>
          )}</tr>)}</tbody>
        </table>
      </div>);
    } else if (noteMarker.test(line)) {
      const note = [line.replace(noteMarker, '')];
      while (noteMarker.test(lines[index] ?? '')) note.push(lines[index++].replace(noteMarker, ''));
      blocks.push(<aside className="answer-note" key={start}>{inline(note.join(' '))}</aside>);
    } else if (marker) {
      const items = [line.replace(marker, '')];
      while (marker.test(lines[index] ?? '')) items.push(lines[index++].replace(marker, ''));
      const List = marker === unordered ? 'ul' : 'ol';
      blocks.push(<List key={start}>{items.map((item, key) => <li key={key}>{inline(item)}</li>)}</List>);
    } else {
      const paragraph = [line];
      while (lines[index] && !heading.test(lines[index]) && !unordered.test(lines[index])
        && !ordered.test(lines[index]) && !noteMarker.test(lines[index]) && !tableHeader(lines, index)) {
        paragraph.push(lines[index++]);
      }
      const nextBlock = lines.slice(index).findIndex(Boolean);
      const nextIndex = nextBlock === -1 ? lines.length : index + nextBlock;
      const next = lines[nextIndex] ?? '';
      const isIntroHeading = blocks.length === 0 && paragraph.length === 1 && line.length <= 140
        && !/[.!?]$/.test(line)
        && (unordered.test(next) || ordered.test(next) || tableHeader(lines, nextIndex));
      blocks.push(isIntroHeading
        ? <h2 key={start}>{inline(line)}</h2>
        : <p key={start}>{inline(paragraph.join('\n'))}</p>);
    }
  }

  return <div className={isReadingPage ? 'answer-content answer-reading-page' : 'answer-content'}>{blocks}</div>;
}
