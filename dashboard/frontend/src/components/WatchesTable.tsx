import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronsUpDown,
  Copy,
  Download,
  Loader2,
  Phone,
  RefreshCw,
  Search,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  fetchWatches,
  type DbOverview,
  type DbTop,
  type WatchContact,
  type WatchRow,
  type WatchStatus,
} from "@/utils/api";
import { formatDateTime, timeAgo } from "@/lib/format";
import { cn } from "@/lib/utils";

interface WatchesTableProps {
  terms: DbTop["terms"] | null;
  pendingContacts: DbOverview["pending_contacts"] | null;
}

const STATUS_LABELS: Record<WatchStatus, string> = {
  pending: "Pending",
  term_ended: "Term ended",
  notified: "Notified",
  error: "Error",
  cancelled: "Cancelled",
};

const CONTACT_LABELS: Record<WatchContact, string> = {
  email: "Email only",
  phone: "Phone only",
  both: "Both",
};

const statusBadgeClass: Record<WatchStatus, string> = {
  pending: "border-yellow-500/25 bg-yellow-500/10 text-yellow-400",
  term_ended: "border-border/60 bg-muted/30 text-muted-foreground",
  notified: "border-green-500/25 bg-green-500/10 text-green-400",
  error: "border-red-500/25 bg-red-500/10 text-red-400",
  cancelled: "border-border/60 bg-muted/30 text-muted-foreground",
};

const PAGE_SIZE = 25;

function FilterSelect({
  label,
  value,
  options,
  onChange,
}: {
  /** What is shown while nothing is filtered, like "All terms" */
  label: string;
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger className="w-[150px]" aria-label={label}>
        <SelectValue placeholder={label} />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="">{label}</SelectItem>
        {options.map((option) => (
          <SelectItem key={option.value} value={option.value}>
            {option.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function toOptions(labels: Record<string, string>) {
  return Object.entries(labels).map(([value, label]) => ({ value, label }));
}

function PhoneDigits({ row }: { row: WatchRow }) {
  return (
    <span
      className="inline-flex items-center gap-1.5 text-sm text-muted-foreground"
      title={row.phone_digits ? undefined : "The number is deleted when a watch is over"}
    >
      <Phone className="h-3 w-3 shrink-0" />
      {row.phone_digits ? `···${row.phone_digits}` : "Deleted number"}
    </span>
  );
}

function EmailButton({ email, onCopy }: { email: string; onCopy: (email: string) => void }) {
  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        onCopy(email);
      }}
      className="group inline-flex max-w-full items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground"
      title={email}
    >
      <span className="truncate">{email}</span>
      <Copy className="h-3 w-3 shrink-0 opacity-0 transition-opacity group-hover:opacity-60" />
    </button>
  );
}

function Detail({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <span className="text-[10px] font-bold tracking-wider text-muted-foreground uppercase">
        {label}
      </span>
      <div className="font-mono">{children}</div>
    </div>
  );
}

function downloadCsv(rows: WatchRow[]) {
  const headers = [
    "ID",
    "Term",
    "Course Code",
    "Section",
    "Email",
    "Phone (last 2 digits)",
    "Contact",
    "Status",
    "Created At",
    "Last Checked At",
    "Notified At",
    "Notify Fail Count",
  ];
  const lines = rows.map((r) =>
    [
      r.id,
      r.term_id,
      r.course_code,
      r.section_display,
      r.email ?? "",
      r.phone_digits ?? "",
      CONTACT_LABELS[r.contact],
      STATUS_LABELS[r.status] ?? r.status,
      r.created_at,
      r.last_checked_at ?? "",
      r.notified_at ?? "",
      r.notify_fail_count,
    ]
      .map((cell) => `"${String(cell).replaceAll('"', '""')}"`)
      .join(",")
  );
  const blob = new Blob([[headers.join(","), ...lines].join("\n")], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `watch-requests-${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

export const WatchesTable: React.FC<WatchesTableProps> = ({ terms, pendingContacts }) => {
  const [data, setData] = useState<{
    watches: WatchRow[];
    total: number;
    pages: number;
    page: number;
  } | null>(null);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState<WatchStatus | "">("");
  const [contact, setContact] = useState<WatchContact | "">("");
  const [term, setTerm] = useState("");
  const [page, setPage] = useState(1);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const load = useCallback(
    async (opts: { page?: number; silent?: boolean } = {}) => {
      if (!opts.silent) setLoading(true);
      setError(null);
      try {
        const result = await fetchWatches({
          page: opts.page ?? page,
          limit: PAGE_SIZE,
          search,
          status,
          contact,
          term,
        });
        setData(result);
        setPage(result.page);
        setExpanded(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Failed to load watches");
      } finally {
        setLoading(false);
      }
    },
    [page, search, status, contact, term]
  );

  useEffect(() => {
    load({ silent: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => load({ page: 1 }), 400);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [search, status, contact, term]);

  const copyEmail = useCallback((email: string) => {
    navigator.clipboard.writeText(email).then(
      () => toast.success("Email copied", { description: email }),
      () => toast.error("Failed to copy email")
    );
  }, []);

  const selectedWatches = useMemo(() => data?.watches ?? [], [data]);

  const showEmpty = !loading && !error && data && data.watches.length === 0;

  return (
    <Card className="bg-card/40 backdrop-blur-sm">
      <CardHeader>
        <CardTitle className="text-sm font-bold tracking-tight">Watch Requests</CardTitle>
        <CardDescription className="flex flex-wrap items-center justify-between gap-3">
          <span>{data ? `${data.total.toLocaleString()} requests match` : "Querying SQLite…"}</span>
          {pendingContacts && (
            <span>
              Pending now: {pendingContacts.email.toLocaleString()} by email,{" "}
              {pendingContacts.phone.toLocaleString()} by phone,{" "}
              {pendingContacts.both.toLocaleString()} by both
            </span>
          )}
        </CardDescription>
      </CardHeader>

      <div className="flex flex-col gap-3 px-6 lg:flex-row lg:items-center">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Course, email or last 2 digits…"
            className="pl-9"
          />
        </div>
        <div className="flex flex-wrap gap-2">
          <FilterSelect
            label="All statuses"
            value={status}
            options={toOptions(STATUS_LABELS)}
            onChange={(value) => setStatus(value as WatchStatus | "")}
          />
          <FilterSelect
            label="All contacts"
            value={contact}
            options={toOptions(CONTACT_LABELS)}
            onChange={(value) => setContact(value as WatchContact | "")}
          />
          <FilterSelect
            label="All terms"
            value={term}
            options={(terms ?? []).map((t) => ({
              value: t.term_id,
              label: `${t.name}${t.finished ? ", ended" : ""} (${t.watch_count.toLocaleString()})`,
            }))}
            onChange={setTerm}
          />
          <Button
            variant="outline"
            size="icon"
            onClick={() => load({ page: 1 })}
            aria-label="Refresh"
          >
            <RefreshCw className={cn("h-4 w-4", loading && "animate-spin")} />
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="gap-2 font-semibold"
            title="Download the rows on this page"
            disabled={selectedWatches.length === 0}
            onClick={() => downloadCsv(selectedWatches)}
          >
            <Download className="h-4 w-4" />
            CSV
          </Button>
        </div>
      </div>

      <CardContent className="pt-4">
        {error && (
          <div className="rounded-lg border border-red-500/25 bg-red-500/10 px-4 py-3 text-sm text-red-400">
            {error}
          </div>
        )}

        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead className="w-8" />
              <TableHead className="w-14">ID</TableHead>
              <TableHead>Course</TableHead>
              <TableHead>Section</TableHead>
              <TableHead>Contact</TableHead>
              <TableHead>Status</TableHead>
              <TableHead>Created</TableHead>
              <TableHead>Notified</TableHead>
              <TableHead className="text-right">Fails</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {loading && !data && (
              <TableRow>
                <TableCell colSpan={9} className="h-24 text-center text-sm text-muted-foreground">
                  <Loader2 className="mx-auto mb-2 h-5 w-5 animate-spin" />
                  Querying SQLite database…
                </TableCell>
              </TableRow>
            )}
            {showEmpty && (
              <TableRow>
                <TableCell colSpan={9} className="h-24 text-center text-sm text-muted-foreground">
                  No watch requests match your filters.
                </TableCell>
              </TableRow>
            )}
            {data?.watches.map((row) => {
              const isExpanded = expanded === row.id;
              return (
                <Fragment key={row.id}>
                  <TableRow
                    className="cursor-pointer"
                    onClick={() => setExpanded(isExpanded ? null : row.id)}
                  >
                    <TableCell className="w-8">
                      {isExpanded ? (
                        <ChevronDown className="h-3.5 w-3.5 text-muted-foreground" />
                      ) : (
                        <ChevronsUpDown className="h-3.5 w-3.5 text-muted-foreground/60" />
                      )}
                    </TableCell>
                    <TableCell className="font-mono text-xs text-muted-foreground">
                      {row.id}
                    </TableCell>
                    <TableCell className="font-semibold">{row.course_code}</TableCell>
                    <TableCell>
                      <span className="rounded-md border border-border/60 bg-muted/30 px-2 py-0.5 font-mono text-xs">
                        {row.section_display}
                      </span>
                    </TableCell>
                    <TableCell className="max-w-[220px]">
                      <div className="flex flex-col items-start gap-0.5">
                        {row.email && <EmailButton email={row.email} onCopy={copyEmail} />}
                        {(row.phone_digits || row.contact === "phone") && <PhoneDigits row={row} />}
                      </div>
                    </TableCell>
                    <TableCell>
                      <Badge variant="outline" className={statusBadgeClass[row.status]}>
                        {STATUS_LABELS[row.status] ?? row.status}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="cursor-default">{timeAgo(row.created_at)}</span>
                        </TooltipTrigger>
                        <TooltipContent>{formatDateTime(row.created_at)}</TooltipContent>
                      </Tooltip>
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {row.notified_at ? (
                        <span className="text-green-400">{timeAgo(row.notified_at)}</span>
                      ) : (
                        <span className="text-muted-foreground/50">—</span>
                      )}
                    </TableCell>
                    <TableCell className="text-right">
                      <span
                        className={cn(
                          "font-mono text-xs",
                          row.notify_fail_count > 0
                            ? "font-bold text-red-400"
                            : "text-muted-foreground/50"
                        )}
                      >
                        {row.notify_fail_count}
                      </span>
                    </TableCell>
                  </TableRow>
                  {isExpanded && (
                    <TableRow className="border-0 bg-muted/20 hover:bg-muted/20">
                      <TableCell colSpan={9} className="py-0">
                        <div className="grid grid-cols-2 gap-x-6 gap-y-1.5 px-6 py-3 text-xs sm:grid-cols-3">
                          <Detail label="Term">
                            {row.term_name} ({row.term_id})
                          </Detail>
                          <Detail label="Section Key">{row.section_key}</Detail>
                          <Detail label="Last Checked">
                            {formatDateTime(row.last_checked_at)}
                          </Detail>
                          <Detail label="Last Notify Attempt">
                            {formatDateTime(row.last_notify_attempt_at)}
                          </Detail>
                          <Detail label="Notify Failures">{row.notify_fail_count}</Detail>
                          <Detail label="Created">{formatDateTime(row.created_at)}</Detail>
                        </div>
                      </TableCell>
                    </TableRow>
                  )}
                </Fragment>
              );
            })}
          </TableBody>
        </Table>

        {data && data.pages > 1 && (
          <div className="mt-4 flex items-center justify-between gap-3">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 1 || loading}
              onClick={() => load({ page: page - 1 })}
              className="gap-1.5"
            >
              <ChevronLeft className="h-4 w-4" />
              Previous
            </Button>
            <span className="text-xs font-medium text-muted-foreground">
              Page <span className="font-bold text-foreground">{data.page}</span> of {data.pages}
              <span className="hidden sm:inline"> · {data.total.toLocaleString()} rows</span>
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={page >= data.pages || loading}
              onClick={() => load({ page: page + 1 })}
              className="gap-1.5"
            >
              Next
              <ChevronRight className="h-4 w-4" />
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
};

export default WatchesTable;
