/**
 * Геометрия выделения: проверка выпуклости/площади, упорядочивание углов,
 * попадание точки в многоугольник. Чистые функции без DOM.
 * Поддерживает N-угольники (N >= 4), включая 4-точечный quad.
 * @module geometry
 */

/** @typedef {[number, number]} Point2 */

/**
 * Проверяет, что точки образуют строго выпуклый многоугольник
 * в порядке обхода (по или против часовой стрелки).
 * @param {Point2[]} q вершины
 * @returns {boolean} true, если все повороты одного знака
 */
export function quadConvex(q) {
  const n = q.length;
  let pos = 0, neg = 0;
  for (let i = 0; i < n; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % n], [x3, y3] = q[(i + 2) % n];
    const cr = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2);
    if (cr > 1e-9) pos++; else if (cr < -1e-9) neg++;
  }
  return (pos === n || neg === n) && n >= 3;
}

/**
 * Удвоенная знаковая площадь многоугольника по формуле шнуровки.
 * @param {Point2[]} q вершины в порядке обхода
 * @returns {number} удвоенная площадь
 */
export function quadArea2(q) {
  let a = 0;
  const n = q.length;
  for (let i = 0; i < n; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % n];
    a += x1 * y2 - x2 * y1;
  }
  return a;
}

/**
 * Проверяет структуру и конечность координат вершин (N >= 4).
 * @param {unknown} q кандидат
 * @returns {boolean} true для массива N×[x, y] с конечными числами
 */
export function quadFinite(q) {
  return Array.isArray(q) && q.length >= 4 && q.length <= 32 &&
    q.every(p => Array.isArray(p) && p.length === 2 && Number.isFinite(+p[0]) && Number.isFinite(+p[1]));
}

/**
 * Полная валидация: структура, выпуклость и ненулевая площадь.
 * @param {unknown} q проверяемый полигон
 * @returns {boolean} true, если геометрия пригодна для рендера
 */
export function quadValid(q) {
  return quadFinite(q) && quadConvex(q) && Math.abs(quadArea2(q)) > 1e-6;
}

/**
 * Упорядочивает точки по часовой стрелке, начиная с левого верхнего
 * угла (минимальная сумма x+y). Возвращает null для некорректных координат.
 * Для 4 точек даёт привычный порядок TL → TR → BR → BL.
 * @param {Point2[]} q точки в произвольном порядке
 * @returns {Point2[]|null} упорядоченные углы или null
 */
export function orderQuad(q) {
  if (!quadFinite(q)) return null;
  const pts = q.map(p => [+p[0], +p[1]]);
  const n = pts.length;
  const cx = pts.reduce((s, p) => s + p[0], 0) / n;
  const cy = pts.reduce((s, p) => s + p[1], 0) / n;
  const ordered = pts
    .map((p, i) => ({ p, ang: Math.atan2(p[1] - cy, p[0] - cx), i }))
    .sort((a, b) => a.ang - b.ang || a.i - b.i)
    .map(x => x.p);
  let start = 0;
  for (let i = 1; i < n; i++) {
    if (ordered[i][0] + ordered[i][1] < ordered[start][0] + ordered[start][1]) start = i;
  }
  let rot = ordered.slice(start).concat(ordered.slice(0, start));
  if (quadArea2(rot) < 0) rot = [rot[0], ...rot.slice(1).reverse()];
  return rot;
}

/**
 * Тест «точка внутри многоугольника» (алгоритм чёт-нечет).
 * @param {number} x координата точки
 * @param {number} y координата точки
 * @param {Point2[]} pts вершины многоугольника
 * @returns {boolean} true, если точка внутри
 */
export function pointInPoly(x, y, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i], [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / ((yj - yi) || 1e-12) + xi) inside = !inside;
  }
  return inside;
}

/**
 * Проекция точки на отрезок.
 * @param {number} px
 * @param {number} py
 * @param {Point2} a
 * @param {Point2} b
 * @returns {{t:number, x:number, y:number, d:number}}
 */
export function projectToSegment(px, py, a, b) {
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const len2 = dx * dx + dy * dy;
  const t = len2 > 1e-12 ? Math.max(0, Math.min(1, ((px - a[0]) * dx + (py - a[1]) * dy) / len2)) : 0;
  const x = a[0] + dx * t, y = a[1] + dy * t;
  return { t, x, y, d: Math.hypot(px - x, py - y) };
}

/**
 * Вставляет точку в ближайшее ребро многоугольника (если достаточно близко).
 * @param {Point2[]} pts вершины
 * @param {number} x точка X (в координатах pts)
 * @param {number} y точка Y
 * @param {number} maxDist максимальное расстояние
 * @returns {{pts: Point2[], index: number}|null} новый полигон и индекс точки
 */
export function insertPointOnEdge(pts, x, y, maxDist) {
  if (!Array.isArray(pts) || pts.length < 3) return null;
  let best = null;
  for (let i = 0; i < pts.length; i++) {
    const j = (i + 1) % pts.length;
    const p = projectToSegment(x, y, pts[i], pts[j]);
    if (p.t <= 0.02 || p.t >= 0.98) continue; // не рядом с вершиной
    if (!best || p.d < best.d) best = { i, j, ...p };
  }
  if (!best || best.d > maxDist) return null;
  const next = pts.map(p => [+p[0], +p[1]]);
  next.splice(best.j === 0 ? next.length : best.j, 0, [best.x, best.y]);
  // index вставленной точки
  const idx = best.j === 0 ? next.length - 1 : best.j;
  return { pts: next, index: idx };
}

/**
 * Удаляет точку по индексу, если после удаления полигон остаётся валидным (>=4).
 * @param {Point2[]} pts
 * @param {number} index
 * @returns {Point2[]|null}
 */
export function removePoint(pts, index) {
  if (!Array.isArray(pts) || pts.length <= 4) return null;
  if (index < 0 || index >= pts.length) return null;
  const next = pts.filter((_, i) => i !== index);
  return quadValid(next) ? next : null;
}
