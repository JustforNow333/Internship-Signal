import { number } from "./format.js";

export function StatTile({ label, value, previous, days, note, absent = "Not recorded" }) {
  const missing = value === null || value === undefined;
  let change = null;
  if (!missing && previous !== null && previous !== undefined) {
    const difference = value - previous;
    const period = days === 1 ? "the day before" : `the ${days} days before`;
    change =
      difference === 0
        ? `Same as ${period}`
        : `${difference > 0 ? "▲" : "▼"} ${number(Math.abs(difference))} ${
            difference > 0 ? "more" : "fewer"
          } than ${period}`;
  }
  return (
    <div className="admin-tile">
      <p className="admin-tile-label">{label}</p>
      <p className="admin-tile-value">{number(value)}</p>
      <p className="admin-tile-note">{missing ? absent : change || note || " "}</p>
    </div>
  );
}

export function Section({ title, hint, children }) {
  return (
    <section className="admin-section">
      <h2>{title}</h2>
      {hint && <p className="admin-hint">{hint}</p>}
      {children}
    </section>
  );
}

export function Table({ columns, rows, empty, caption }) {
  if (!rows.length) return <p className="admin-empty">{empty}</p>;
  return (
    <div className="admin-table-scroll">
      <table className="admin-table">
        {caption && <caption className="sr-only">{caption}</caption>}
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column.key} scope="col" className={column.numeric ? "is-number" : undefined}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={row.key ?? index}>
              {columns.map((column) => (
                <td key={column.key} className={column.numeric ? "is-number" : undefined}>
                  {column.render ? column.render(row) : row[column.key]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
