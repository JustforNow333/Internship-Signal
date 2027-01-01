// Small single-series charts. Colors and sizes are classes and SVG attributes:
// the site's policy refuses inline styles.
import { useEffect, useRef, useState } from "react";
import { day, number } from "./format.js";

const HEIGHT = 110;

function useWidth(fallback) {
  const ref = useRef(null);
  const [width, setWidth] = useState(fallback);
  useEffect(() => {
    if (!ref.current || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width > 0) setWidth(entry.contentRect.width);
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

// A column rounded at the top only, standing on the baseline.
function column(x, width, height) {
  const radius = Math.min(4, width / 2, height);
  const top = HEIGHT - height;
  return (
    `M${x},${HEIGHT}V${top + radius}Q${x},${top} ${x + radius},${top}` +
    `H${x + width - radius}Q${x + width},${top} ${x + width},${top + radius}V${HEIGHT}Z`
  );
}

// One value per day. `null` is a day that was not recorded, drawn as a shaded
// band so it never reads as zero.
export function DailyBars({ title, points, noun, peakText }) {
  const [ref, width] = useWidth(320);
  const [active, setActive] = useState(null);
  const recorded = points.filter((point) => point.value !== null);
  const peak = Math.max(1, ...recorded.map((point) => point.value));
  const total = recorded.reduce((sum, point) => sum + point.value, 0);
  const slot = width / points.length;
  const bar = Math.min(24, Math.max(1, slot - 2));
  const describe = (point) =>
    `${day(point.date)}: ${
      point.value === null ? "not recorded" : `${number(point.value)} ${noun}`
    }`;
  const move = (event) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!step) return;
    event.preventDefault();
    setActive((current) => {
      const from = current ?? (step > 0 ? -1 : points.length);
      return Math.min(points.length - 1, Math.max(0, from + step));
    });
  };

  return (
    <figure className="admin-chart">
      <figcaption>
        <span className="admin-chart-title">{title}</span>
        <span className="admin-chart-readout" aria-live="polite">
          {active === null || !points[active]
            ? recorded.length
              ? (peakText || ((value) => `Peak ${number(value)} in a day`))(
                  Math.max(0, ...recorded.map((p) => p.value)),
                )
              : "Not recorded yet"
            : describe(points[active])}
        </span>
      </figcaption>
      <div
        ref={ref}
        className="admin-chart-plot"
        tabIndex={0}
        role="group"
        aria-label={`${title} by day. Use the arrow keys to read each day.`}
        onKeyDown={move}
        onPointerLeave={() => setActive(null)}
        onBlur={() => setActive(null)}
      >
        <svg width={width} height={HEIGHT + 1} aria-hidden="true">
          {points.map((point, index) => {
            const x = index * slot;
            const height = point.value ? Math.max(2, (point.value / peak) * (HEIGHT - 6)) : 0;
            return (
              <g key={point.date} onPointerEnter={() => setActive(index)}>
                <rect
                  className={point.value === null ? "admin-unrecorded" : "admin-hit"}
                  x={x}
                  y={0}
                  width={slot}
                  height={HEIGHT}
                />
                {height > 0 && (
                  <path
                    className={index === active ? "admin-bar is-active" : "admin-bar"}
                    d={column(x + (slot - bar) / 2, bar, height)}
                  />
                )}
              </g>
            );
          })}
          <line className="admin-baseline" x1={0} x2={width} y1={HEIGHT + 0.5} y2={HEIGHT + 0.5} />
        </svg>
      </div>
      <div className="admin-chart-axis">
        <span>{day(points[0]?.date)}</span>
        <span>{day(points[points.length - 1]?.date)}</span>
      </div>
      <span className="sr-only">
        {title}: {number(total)} {noun} across the recorded days.
      </span>
    </figure>
  );
}

// A horizontal bar showing `value` out of `max`.
export function Meter({ value, max }) {
  const filled = max > 0 ? Math.min(100, (100 * value) / max) : 0;
  return (
    <svg
      className="admin-meter"
      viewBox="0 0 100 8"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <rect className="admin-meter-track" width="100" height="8" />
      {filled > 0 && <rect className="admin-meter-fill" width={filled} height="8" />}
    </svg>
  );
}
