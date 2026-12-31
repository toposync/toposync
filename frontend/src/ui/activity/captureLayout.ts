import type { Capture, CapturePage } from "../../util/captures";

export type Placement = { index: number; top: number; left: number; width: number; height: number; stacked: boolean };

// Include the caption and both borders. The photo gets all remaining space.
const caption = 76;

function aspectRatio(item?: Capture) {
  const width = item?.image_width;
  const height = item?.image_height;
  return width && height && Number.isSafeInteger(width) && Number.isSafeInteger(height) && width > 0 && height > 0
    ? width / height : undefined;
}

function storyHeight(width: number, ratio: number, strip: boolean, stacked: boolean) {
  // On a narrow screen the landscape photo gets its own row above the story.
  if (stacked) return Math.round(Math.max(92, (width - 18) / ratio)) + (strip ? 154 : 102);
  const frame = Math.min(width * 0.38, 280);
  return Math.round(Math.min(248, Math.max(strip ? 162 : 120, frame / ratio + 24)));
}

export function captureLayout(page: CapturePage, width: number, viewportHeight: number, timeline: boolean) {
  const gap = width < 660 ? 8 : 12;
  const single = timeline || width < 272 || page.total === 1;
  const count = single ? 1 : Math.max(2, Math.floor((width + gap) / (width < 660 ? 162 : 224)));
  const size = (width - gap * (count - 1)) / count;
  const columns = Array.from({ length: count }, () => [] as Placement[]);
  const heights = columns.map(() => 0);
  const placements: Placement[] = [];
  const length = timeline ? page.groups.length : page.markers.length;
  // Leave room to see a complete portrait even in the short gallery under a chart.
  const maxFrame = Math.max(108, Math.min(viewportHeight - caption - gap, single ? 560 : size * 2));
  for (let index = 0; index < length; ++index) {
    const group = timeline ? page.groups[index] : undefined;
    const ratio = aspectRatio(group ? group.markers[0] : page.markers[index]);
    const stacked = timeline && width < 480 && (ratio ?? 0) >= 1.25;
    let column = heights.indexOf(Math.min(...heights));
    let span = 1;
    const shortest = heights[column];
    let top = shortest;
    // Widen panoramic shots across adjacent lanes when doing so leaves only a small gap.
    // The first lane owns the tile for virtualization, so it is still rendered just once.
    if (ratio && ratio > 2 && count > 1) {
      const desired = Math.min(count, Math.ceil(ratio / 2));
      for (let lanes = 2; lanes <= desired; ++lanes) {
        const left = column > 0 ? heights[column - 1] : Infinity;
        const right = heights[column + span] ?? Infinity;
        const next = Math.min(left, right);
        if (next - shortest > 80) break;
        if (left < right) --column;
        top = Math.max(top, next);
        span = lanes;
      }
    }
    const tileWidth = (size + gap) * span - gap;
    // Legacy images get a stable neutral frame. Never redistribute lanes as previews decode.
    const frame = Math.round(Math.min(maxFrame, Math.max(84, (tileWidth - 2) / (ratio ?? 1))));
    const height = group ? storyHeight(width, ratio ?? 1.6, group.markers.length > 1, stacked) : frame + caption;
    const placement = { index, left: (size + gap) * column, width: tileWidth, top, height, stacked };
    columns[column].push(placement);
    placements.push(placement);
    heights.fill(top + height + gap, column, column + span);
  }
  return { columns, placements, height: Math.max(0, Math.max(...heights) - gap) };
}
