import { useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { ErrorNotice } from "./components";
import { request } from "./lib/api";
import type { MasterKind, MasterSchemas } from "./lib/masters";

type Mode = MasterSchemas["ImportUploadRequest"]["mode"];

export function MasterImportPanel({
  kind,
  path,
  onImported,
}: {
  kind: MasterKind;
  path: string;
  onImported: () => Promise<void>;
}) {
  const [file, setFile] = useState<File | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const upload = useMutation({
    mutationFn: ({ file, mode }: { file: File; mode: Mode }) => {
      const form = new FormData();
      form.set("file", file);
      form.set("mode", mode);
      return request<MasterSchemas["ImportResult"]>(path, {
        method: "POST",
        body: form,
      });
    },
    onSuccess: async (result) => {
      if (result.created > 0) {
        setFile(null);
        if (input.current) input.current.value = "";
        await onImported();
      }
    },
  });
  const result = upload.data;
  const ready =
    upload.variables?.mode === "preview" && result?.issues.length === 0;
  return (
    <section
      id="master-import"
      className="panel master-editor"
      aria-labelledby="master-import-title"
    >
      <h2 id="master-import-title">Import {kind} from CSV</h2>
      <p id="master-import-help" className="muted">
        Add up to 200 new records per UTF-8 CSV file. Preview the file to see
        which rows need changes.{" "}
        {kind === "items" &&
          "Enter the code of an active unit in this company."}
      </p>
      <a
        className="text-button"
        href={`/api/v1/${path}`}
        download={`tessuvra-${kind}-template.csv`}
      >
        Download CSV template
      </a>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (file) upload.mutate({ file, mode: "preview" });
        }}
      >
        <label>
          CSV file
          <input
            ref={input}
            type="file"
            accept=".csv,text/csv"
            aria-describedby="master-import-help"
            disabled={upload.isPending}
            onChange={(event) => {
              setFile(event.target.files?.[0] ?? null);
              upload.reset();
            }}
          />
        </label>
        <div className="form-actions">
          <button className="secondary" disabled={!file || upload.isPending}>
            Preview CSV
          </button>
          {file && ready && (
            <button
              type="button"
              className="primary"
              onClick={() => upload.mutate({ file, mode: "import" })}
              disabled={upload.isPending}
            >
              Import {result.rows} {result.rows === 1 ? "record" : "records"}
            </button>
          )}
        </div>
      </form>
      {upload.error && <ErrorNotice error={upload.error} />}
      {upload.isPending && (
        <p role="status">
          {upload.variables.mode === "preview"
            ? "Checking CSV…"
            : "Importing records…"}
        </p>
      )}
      {ready && (
        <p role="status">
          {result.rows} {result.rows === 1 ? "row is" : "rows are"} ready to
          import.
        </p>
      )}
      {result && result.created > 0 && (
        <p role="status" className="success">
          Imported {result.created}{" "}
          {result.created === 1 ? "record" : "records"}.
        </p>
      )}
      {result && result.issues.length > 0 && (
        <div className="error-notice" role="alert">
          <p>
            Correct these issues and choose the updated file. No records were
            imported.
          </p>
          <ul>
            {result.issues.map(({ line, message }, index) => (
              <li key={index}>
                <strong>Line {line}</strong> {message}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
