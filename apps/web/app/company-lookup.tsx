import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ErrorNotice, useCompany } from "./components";
import { companyPath, request, type Page } from "./lib/api";
export type Choice = {
  id: string;
  code?: string;
  number?: string | null;
  name?: string;
  title?: string;
  customer_name?: string;
  base_unit_code?: string;
};
export function CompanyLookup({
  endpoint,
  label,
  onSelect,
}: {
  endpoint: string;
  label: string;
  onSelect: (row: Choice) => void;
}) {
  const company = useCompany(),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1);
  const join = endpoint.includes("?") ? "&" : "?";
  const rows = useQuery({
    queryKey: [
      "lookup",
      company.tenant.id,
      company.company.id,
      endpoint,
      search,
      page,
    ],
    queryFn: ({ signal }) =>
      request<Page<Choice>>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `${endpoint}${join}search=${encodeURIComponent(search)}&page=${page}`,
        ),
        { signal },
      ),
  });
  return (
    <fieldset className="lookup">
      <legend>{label}</legend>
      <label>
        Search {label.toLowerCase()}
        <input
          type="search"
          maxLength={100}
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            setPage(1);
          }}
        />
      </label>
      {rows.error && <ErrorNotice error={rows.error} />}
      <ul className="lookup-results">
        {rows.data?.results.map((row) => (
          <li key={row.id}>
            <span>
              {row.code || row.number} ·{" "}
              {row.name || row.title || row.customer_name}
            </span>
            <button
              type="button"
              className="text-button"
              aria-label={`Select ${row.code || row.number}`}
              onClick={() => onSelect(row)}
            >
              Select
            </button>
          </li>
        ))}
      </ul>
      {rows.isPending && <p role="status">Loading choices…</p>}
      {rows.data?.count === 0 && <p>No matching choices.</p>}
      <div className="pagination">
        <button
          type="button"
          className="secondary"
          disabled={!rows.data?.previous}
          onClick={() => setPage(page - 1)}
        >
          Previous choices
        </button>
        <span>Page {page}</span>
        <button
          type="button"
          className="secondary"
          disabled={!rows.data?.next}
          onClick={() => setPage(page + 1)}
        >
          Next choices
        </button>
      </div>
    </fieldset>
  );
}
