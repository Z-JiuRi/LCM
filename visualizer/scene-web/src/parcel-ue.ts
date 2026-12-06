import type { Footprint, XY } from './types';

function ringRelation(ring: XY[], x: number, y: number): 'inside' | 'outside' | 'boundary' {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [ax, ay] = ring[j];
    const [bx, by] = ring[i];
    if (x >= Math.min(ax, bx) && x <= Math.max(ax, bx)
        && y >= Math.min(ay, by) && y <= Math.max(ay, by)
        && (bx - ax) * (y - ay) === (by - ay) * (x - ax)) return 'boundary';
    if ((ay > y) !== (by > y) && x < ax + (bx - ax) * (y - ay) / (by - ay)) inside = !inside;
  }
  return inside ? 'inside' : 'outside';
}

export function countParcelUEPositions(footprints: Footprint[], positions: Float32Array) {
  const counts = new Uint32Array(footprints.length);
  const grid = new Map<string, {
    index: number; shell: XY[]; holes: XY[][]; minX: number; minY: number; maxX: number; maxY: number;
  }[]>();
  const cell = (coordinate: number) => Math.floor(coordinate / 100);
  footprints.forEach((footprint, index) => {
    const shell = Array.isArray(footprint) ? footprint : footprint.outer;
    const holes = Array.isArray(footprint) ? [] : footprint.holes ?? [];
    const xs = shell.map(point => point[0]);
    const ys = shell.map(point => point[1]);
    const parcel = {
      index, shell, holes, minX: Math.min(...xs), minY: Math.min(...ys), maxX: Math.max(...xs), maxY: Math.max(...ys)
    };
    for (let x = cell(parcel.minX); x <= cell(parcel.maxX); x++) {
      for (let y = cell(parcel.minY); y <= cell(parcel.maxY); y++) {
        const key = `${x},${y}`;
        const candidates = grid.get(key);
        if (candidates) candidates.push(parcel);
        else grid.set(key, [parcel]);
      }
    }
  });

  // Match the CSI export convention: include boundaries and take the first matching parcel.
  for (let i = 0; i < positions.length; i += 3) {
    const x = positions[i], y = positions[i + 1];
    const candidates = grid.get(`${cell(x)},${cell(y)}`);
    const parcel = candidates?.find(p => x >= p.minX && x <= p.maxX && y >= p.minY && y <= p.maxY
      && ringRelation(p.shell, x, y) !== 'outside'
      && !p.holes.some(hole => ringRelation(hole, x, y) === 'inside'));
    if (parcel) counts[parcel.index]++;
  }
  return counts;
}
