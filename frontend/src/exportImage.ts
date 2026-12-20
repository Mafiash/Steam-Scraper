import { toBlob } from "html-to-image";

// Browsers refuse or silently blank canvases past these sizes, so a very long
// conversation is drawn at a lower resolution instead.
const MAX_SIDE = 16000;
const MAX_AREA = 120_000_000;

/** Draws the element - at its full height, including what is scrolled out of view -
 * and downloads it as a PNG. Elements marked data-export="skip" are left out. */
export async function downloadAsPng(element: HTMLElement, filename: string): Promise<void> {
  // Wide tables scroll sideways on screen. Widen the whole thread by whatever is hidden,
  // so the image shows every column.
  const hidden = Math.max(0, ...Array.from(element.querySelectorAll(".table-wrap"), (t) => t.scrollWidth - t.clientWidth));
  if (hidden > 0) element.style.width = `${element.clientWidth + hidden}px`;
  try {
    await capture(element, filename);
  } finally {
    element.style.width = "";
  }
}

async function capture(element: HTMLElement, filename: string): Promise<void> {
  const width = element.scrollWidth;
  const height = element.scrollHeight;
  const pixelRatio = Math.min(2, MAX_SIDE / height, MAX_SIDE / width, Math.sqrt(MAX_AREA / (width * height)));
  const blob = await toBlob(element, {
    width,
    height,
    pixelRatio,
    backgroundColor: getComputedStyle(document.documentElement).getPropertyValue("--surface").trim(),
    filter: (node) => !(node instanceof HTMLElement && node.dataset.export === "skip"),
  });
  if (!blob) throw new Error("The browser could not create the image.");
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}
