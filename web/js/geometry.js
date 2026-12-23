/**
 * Геометрия щита: проверка выпуклости/площади, упорядочивание углов,
 * попадание точки в многоугольник. Чистые функции без DOM.
 * @module geometry
 */

/**
 * Проверяет, что четыре точки образуют строго выпуклый четырёхугольник
 * в порядке обхода (по или против часовой стрелки).
 * @param {Point2[]} q четыре угла
 * @returns {boolean} true, если все повороты одного знака
 */
export function quadConvex(q) {
  let pos = 0, neg = 0;
  for (let i = 0; i < 4; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % 4], [x3, y3] = q[(i + 2) % 4];
    const cr = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2);
    if (cr > 1e-9) pos++; else if (cr < -1e-9) neg++;
  }
  return pos === 4 || neg === 4;
}

/**
 * Удвоенная знаковая площадь многоугольника по формуле шнуровки.
 * @param {Point2[]} q вершины в порядке обхода
 * @returns {number} удвоенная площадь
 */
export function quadArea2(q) {
  let a = 0;
  for (let i = 0; i < 4; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % 4];
    a += x1 * y2 - x2 * y1;
  }
  return a;
}

/**
 * Проверяет структуру и конечность координат четырёх углов.
 * @param {unknown} q кандидат в quad
 * @returns {boolean} true для массива 4×[x, y] с конечными числами
 */
export function quadFinite(q) {
  return Array.isArray(q) && q.length === 4 &&
    q.every(p => Array.isArray(p) && p.length === 2 && Number.isFinite(+p[0]) && Number.isFinite(+p[1]));
}

/**
 * Полная валидация quad: структура, выпуклость и ненулевая площадь.
 * @param {unknown} q проверяемый quad
 * @returns {boolean} true, если геометрия пригодна для рендера
 */
export function quadValid(q) {
  return quadFinite(q) && quadConvex(q) && Math.abs(quadArea2(q)) > 1e-6;
}

/**
 * Упорядочивает четыре точки по часовой стрелке, начиная с левого верхнего
 * угла (TL → TR → BR → BL). Возвращает null для некорректных координат.
 * @param {Point2[]} q четыре точки в произвольном порядке
 * @returns {Point2[]|null} упорядоченные углы или null
 */
export function orderQuad(q) {
  if (!quadFinite(q)) return null;
  const pts = q.map(p => [+p[0], +p[1]]);
  const cx = pts.reduce((s, p) => s + p[0], 0) / 4;
  const cy = pts.reduce((s, p) => s + p[1], 0) / 4;
  const ordered = pts
    .map((p, i) => ({ p, ang: Math.atan2(p[1] - cy, p[0] - cx), i }))
    .sort((a, b) => a.ang - b.ang || a.i - b.i)
    .map(x => x.p);
  let start = 0;
  for (let i = 1; i < 4; i++)
    if (ordered[i][0] + ordered[i][1] < ordered[start][0] + ordered[start][1]) start = i;
  let rot = ordered.slice(start).concat(ordered.slice(0, start));
  if (quadArea2(rot) < 0) rot = [rot[0], rot[3], rot[2], rot[1]];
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
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
