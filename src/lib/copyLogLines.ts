import type { ClipboardEvent } from "react";
import type { LogLineViewModel } from "../types/domain";

// The browser copies every column of a log entry as a line of its own. A selection over several
// columns is copied as whole log lines instead. `lines` are the children of `.log-lines`, in order.
// The window listens, because a drag above the list can start the selection in another section.
export function copyLogLines(event: ClipboardEvent<HTMLElement>, lines: LogLineViewModel[]) {
  const selection = window.getSelection();
  const list = event.currentTarget.querySelector(".log-lines");
  if (!selection?.rangeCount || !list) {
    return;
  }
  const range = selection.getRangeAt(0);
  const cells: string[] = [];
  const selected = lines.filter((_, index) => {
    const texts = Array.from(list.children[index]?.children ?? [])
      .map((cell) => selectedText(range, cell))
      .filter(Boolean);
    cells.push(...texts);
    return texts.length > 0;
  });
  // A selection with any other text is copied as the browser does it.
  if (cells.length > 1 && withoutSpaces(cells.join("")) === withoutSpaces(selection.toString())) {
    event.clipboardData.setData("text/plain", selected.map((line) => line.text).join("\n"));
    event.preventDefault();
  }
}

function withoutSpaces(value: string) {
  return value.replace(/\s+/g, "");
}

function selectedText(range: Range, element: Element) {
  if (!range.intersectsNode(element)) {
    return "";
  }
  const part = document.createRange();
  part.selectNodeContents(element);
  if (range.compareBoundaryPoints(Range.START_TO_START, part) > 0) {
    part.setStart(range.startContainer, range.startOffset);
  }
  if (range.compareBoundaryPoints(Range.END_TO_END, part) < 0) {
    part.setEnd(range.endContainer, range.endOffset);
  }
  return part.toString();
}
