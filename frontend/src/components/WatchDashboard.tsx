import React, { useState, useMemo, useEffect } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  getUserWatches,
  cancelUserWatch,
  UserWatch,
  getAuthStatus,
  stopTexts,
  setDeviceWatches,
} from "../services/api";
import { useAddWatchRequest, usePushKey, useTerms } from "../hooks/useCourseData";
import { findSubscription, getSubscription, isPushWanted } from "../lib/push";
import { toast } from "sonner";
import { Button } from "../components/ui/button";
import { Loader2, Trash2, Search, Filter, History, RefreshCw } from "lucide-react";
import { Badge } from "../components/ui/badge";
import { Input } from "../components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../components/ui/select";
import DonationBanner from "./DonationBanner";
import NotifyDevice from "./NotifyDevice";

export const WatchDashboard: React.FC = () => {
  const queryClient = useQueryClient();
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [showBanner, setShowBanner] = useState(false);

  useEffect(() => {
    try {
      const dismissedAt = localStorage.getItem("universeaty_donation_banner_dismissed_at");
      const now = Date.now();
      // Show banner if never dismissed or dismissed more than 7 days ago
      if (!dismissedAt || now - parseInt(dismissedAt) > 7 * 24 * 60 * 60 * 1000) {
        setShowBanner(true);
      }
    } catch (e) {
      console.warn("Failed to access localStorage for donation banner", e);
    }
  }, []);

  const handleDismissBanner = () => {
    setShowBanner(false);
    try {
      localStorage.setItem("universeaty_donation_banner_dismissed_at", Date.now().toString());
    } catch (e) {
      console.warn("Failed to set localStorage for donation banner", e);
    }
  };

  const { data: terms } = useTerms();

  const {
    data: watches,
    isLoading,
    isError,
  } = useQuery<UserWatch[]>({
    queryKey: ["userWatches"],
    queryFn: getUserWatches,
    retry: false, // Don't retry if unauthorized
  });

  const { data: authData } = useQuery({
    queryKey: ["authStatus"],
    queryFn: getAuthStatus,
    retry: false,
  });

  const cancelMutation = useMutation({
    mutationFn: cancelUserWatch,
    onSuccess: () => {
      toast.success("Watch request cancelled");
      queryClient.invalidateQueries({ queryKey: ["userWatches"] });
    },
    onError: () => {
      toast.error("Failed to cancel watch request");
    },
  });

  const pushKey = usePushKey();
  const watchAgainMutation = useAddWatchRequest();
  const watchAgain = (w: UserWatch) =>
    watchAgainMutation.mutate(
      {
        email: authData?.email || "",
        term_id: w.term_id,
        course_code: w.course_code,
        section_key: w.section_key,
        pushKey: isPushWanted() ? pushKey : null,
      },
      {
        onSuccess: () => {
          toast.success("Watch request restarted successfully");
          queryClient.invalidateQueries({ queryKey: ["userWatches"] });
          queryClient.invalidateQueries({ queryKey: ["deviceWatches"] });
        },
        onError: (error: Error) => {
          toast.error(error.message || "Failed to restart watch request");
        },
      }
    );

  /** The active watches that notify this device */
  const deviceWatchesKey = ["deviceWatches", authData?.email];
  const { data: deviceWatches, isPending: isLoadingDevice } = useQuery<number[]>({
    queryKey: deviceWatchesKey,
    queryFn: async () => {
      const subscription = await findSubscription();
      return subscription ? setDeviceWatches(subscription) : [];
    },
    enabled: !!pushKey && !!authData?.email,
    retry: false,
  });

  const notifyDeviceMutation = useMutation({
    mutationFn: async ({ key, isOn }: { key: string; isOn: boolean }) =>
      setDeviceWatches(await getSubscription(key), isOn),
    onSuccess: (ids) => queryClient.setQueryData(deviceWatchesKey, ids),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to change notifications");
    },
  });

  const stopTextsMutation = useMutation({
    mutationFn: stopTexts,
    onSuccess: () => {
      toast.success("Texts stopped. You'll still get alerts by email.");
      queryClient.invalidateQueries({ queryKey: ["userWatches"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || "Failed to stop texts");
    },
  });

  const filteredWatches = useMemo(() => {
    if (!watches) return [];
    return watches.filter((w) => {
      const searchLower = searchQuery.toLowerCase();
      const matchesSearch =
        w.course_code.toLowerCase().includes(searchLower) ||
        w.section_display.toLowerCase().includes(searchLower);

      const matchesStatus = statusFilter === "all" || w.status === statusFilter;

      return matchesSearch && matchesStatus;
    });
  }, [watches, searchQuery, statusFilter]);

  const isOldTerm = (term_id: string) => {
    if (!terms) return false;
    const term = terms.find((t) => t.id === term_id);
    return !term || !!term.finished;
  };
  const activeWatches = filteredWatches.filter(
    (w) => w.status !== "cancelled" && !isOldTerm(w.term_id)
  );
  const cancelledWatches = filteredWatches.filter(
    (w) => w.status === "cancelled" && !isOldTerm(w.term_id)
  );
  const oldTermWatches = filteredWatches.filter((w) => isOldTerm(w.term_id));

  const pendingWatches = (watches ?? []).filter(
    (w) => w.status === "pending" && !isOldTerm(w.term_id)
  );
  const notifyingCount = pendingWatches.filter((w) => deviceWatches?.includes(w.id)).length;

  if (isLoading) {
    return (
      <div className="flex justify-center py-12">
        <Loader2 className="animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (isError) {
    return (
      <div className="py-12 text-center text-sm text-balance text-destructive">
        Failed to load watches. Please try logging in again.
      </div>
    );
  }

  const renderWatch = (w: UserWatch) => {
    const term = terms?.find((t) => t.id === w.term_id);
    const termName = term ? term.name : w.term_id;

    return (
      <div
        key={w.id}
        className="group relative rounded-xl border border-border/50 bg-muted/10 p-4 backdrop-blur-sm transition-colors hover:border-border hover:bg-muted/20 sm:p-5"
      >
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0 space-y-1.5">
            <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
              <span className="text-lg font-bold tracking-tight">{w.course_code}</span>
              <span className="text-sm font-medium text-muted-foreground">{w.section_display}</span>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="rounded-md border border-border/40 bg-muted/40 px-2 py-0.5 text-[11px] font-semibold tracking-wide text-muted-foreground uppercase">
                {new Date(w.created_at + "Z").toLocaleDateString(undefined, {
                  month: "short",
                  day: "numeric",
                  year: "numeric",
                })}
              </span>
              <span className="rounded-md border border-primary/20 bg-primary/10 px-2 py-0.5 text-[11px] font-semibold tracking-wide text-primary uppercase">
                {termName}
              </span>
              {w.phone_digits && (
                <span
                  className="rounded-md border border-border/40 bg-muted/40 px-2 py-0.5 text-[11px] font-semibold tracking-wide text-muted-foreground uppercase"
                  title={`Also texts the number ending in ${w.phone_digits}`}
                >
                  Texts &bull;&bull;{w.phone_digits}
                </span>
              )}
            </div>
          </div>

          <div className="-mb-2 flex items-center justify-between gap-2 border-t border-border/40 pt-2 sm:mb-0 sm:shrink-0 sm:border-none sm:pt-0">
            <div className="flex gap-2">
              {w.status === "pending" && isOldTerm(w.term_id) && (
                <Badge
                  variant="outline"
                  className="px-2.5 py-1 font-semibold text-muted-foreground"
                >
                  Term ended
                </Badge>
              )}
              {w.status === "pending" && !isOldTerm(w.term_id) && (
                <Badge
                  variant="secondary"
                  className="border-yellow-500/20 bg-yellow-500/10 px-2.5 py-1 font-semibold text-yellow-500"
                >
                  Pending
                </Badge>
              )}
              {w.status === "notified" && (
                <Badge
                  variant="outline"
                  className="border-green-500/25 bg-green-500/10 px-2.5 py-1 font-semibold text-green-400 hover:bg-green-500/10"
                >
                  Notified
                </Badge>
              )}
              {w.status === "error" && (
                <Badge
                  variant="outline"
                  className="border-red-500/25 bg-red-500/10 px-2.5 py-1 font-semibold text-red-400 hover:bg-red-500/10"
                >
                  Error
                </Badge>
              )}
              {w.status === "cancelled" && (
                <Badge
                  variant="outline"
                  className="border-dashed px-2.5 py-1 font-semibold text-muted-foreground"
                >
                  Cancelled
                </Badge>
              )}
            </div>

            {/* Fixed width on desktop so the status badges line up between rows */}
            <div className="-mr-3 flex justify-end sm:mr-0 sm:w-19 sm:gap-1">
              {w.status !== "pending" && !isOldTerm(w.term_id) && (
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-11 rounded-lg text-muted-foreground hover:bg-primary/10 hover:text-primary sm:size-9"
                  onClick={() => watchAgain(w)}
                  disabled={watchAgainMutation.isPending || !authData?.email}
                  title="Watch Again"
                >
                  {watchAgainMutation.isPending &&
                  watchAgainMutation.variables?.section_key === w.section_key &&
                  watchAgainMutation.variables?.course_code === w.course_code ? (
                    <Loader2 className="animate-spin" />
                  ) : (
                    <RefreshCw />
                  )}
                </Button>
              )}

              {w.status !== "cancelled" && (
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-11 rounded-lg text-muted-foreground hover:bg-destructive/10 hover:text-destructive sm:size-9"
                  onClick={() => cancelMutation.mutate(w.id)}
                  disabled={cancelMutation.isPending}
                  title="Cancel Watch"
                >
                  {cancelMutation.isPending && cancelMutation.variables === w.id ? (
                    <Loader2 className="animate-spin" />
                  ) : (
                    <Trash2 />
                  )}
                </Button>
              )}
            </div>
          </div>
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-5 sm:space-y-6">
      {showBanner && watches && watches.length > 0 && (
        <DonationBanner onDismiss={handleDismissBanner} />
      )}

      {watches?.some((w) => w.phone_digits) && (
        <div className="flex flex-col gap-3 rounded-xl border border-border/50 bg-muted/10 p-4 sm:flex-row sm:items-center sm:justify-between sm:gap-6 sm:p-5">
          <p className="text-sm leading-relaxed text-pretty text-muted-foreground">
            Some of your watches also send texts. Stopping them deletes your phone number and keeps
            the email alerts.
          </p>
          <Button
            variant="outline"
            className="h-11 rounded-lg hover:border-destructive/30 hover:bg-destructive/5 hover:text-destructive sm:h-9"
            onClick={() => stopTextsMutation.mutate()}
            disabled={stopTextsMutation.isPending}
          >
            {stopTextsMutation.isPending && <Loader2 className="animate-spin" />}
            Stop All Texts
          </Button>
        </div>
      )}

      <div className="flex flex-col gap-3 sm:flex-row">
        <div className="relative flex-1">
          <Search className="absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            placeholder="Search course or section..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="h-11 rounded-lg pl-9"
          />
        </div>
        <div className="w-full sm:w-[200px]">
          <Select value={statusFilter} onValueChange={setStatusFilter}>
            <SelectTrigger className="!h-11 w-full rounded-lg">
              <div className="flex items-center gap-2">
                <Filter className="size-4 text-muted-foreground" />
                <SelectValue placeholder="Filter by status" />
              </div>
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">All Statuses</SelectItem>
              <SelectItem value="pending">Pending</SelectItem>
              <SelectItem value="notified">Notified</SelectItem>
              <SelectItem value="error">Error</SelectItem>
              <SelectItem value="cancelled">Cancelled</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      {filteredWatches.length === 0 && !isLoading && !isError ? (
        <div className="rounded-xl border border-dashed border-border/60 bg-card/20 px-6 py-12 text-center">
          <div className="mx-auto mb-4 flex size-12 items-center justify-center rounded-xl bg-muted/30 ring-1 ring-border/50">
            <Search className="size-6 text-muted-foreground" />
          </div>
          <p className="text-sm font-medium text-balance text-muted-foreground">
            {watches?.length === 0
              ? "You don't have any watches yet."
              : "No watches match your search filters."}
          </p>
          {watches && watches.length > 0 && (
            <Button
              variant="link"
              className="mt-1 h-11 sm:h-9"
              onClick={() => {
                setSearchQuery("");
                setStatusFilter("all");
              }}
            >
              Clear filters
            </Button>
          )}
        </div>
      ) : (
        <div className="space-y-6 sm:space-y-8">
          {activeWatches.length > 0 && (
            <section className="flex flex-col gap-3 sm:gap-4">
              <div className="flex flex-wrap items-center justify-between gap-x-4">
                <h3 className="flex items-center gap-2.5 text-base font-semibold tracking-tight sm:text-lg">
                  Active Watches
                  <span className="rounded-md bg-muted/40 px-2 py-0.5 text-xs font-medium text-muted-foreground">
                    {activeWatches.length}
                  </span>
                </h3>
                {pushKey && pendingWatches.length > 0 && (
                  <NotifyDevice
                    publicKey={pushKey}
                    checked={
                      notifyingCount === pendingWatches.length || (notifyingCount > 0 && "mixed")
                    }
                    onChange={(isOn) => notifyDeviceMutation.mutate({ key: pushKey, isOn })}
                    disabled={isLoadingDevice || notifyDeviceMutation.isPending}
                    className="-my-2"
                  />
                )}
              </div>
              <div className="space-y-3">{activeWatches.map(renderWatch)}</div>
            </section>
          )}
          {cancelledWatches.length > 0 && (
            <section className="flex flex-col gap-3 sm:gap-4">
              <h3 className="flex items-center gap-2.5 text-base font-semibold tracking-tight text-muted-foreground sm:text-lg">
                Cancelled
                <span className="rounded-md bg-muted/40 px-2 py-0.5 text-xs font-medium">
                  {cancelledWatches.length}
                </span>
              </h3>
              <div className="space-y-3 opacity-60">{cancelledWatches.map(renderWatch)}</div>
            </section>
          )}
          {oldTermWatches.length > 0 && (
            <section className="flex flex-col gap-3 sm:gap-4">
              <h3 className="flex items-center gap-2 text-base font-semibold tracking-tight text-muted-foreground sm:text-lg">
                <History className="size-4" /> Past Terms
              </h3>
              <div className="space-y-3 opacity-60">{oldTermWatches.map(renderWatch)}</div>
            </section>
          )}
        </div>
      )}
    </div>
  );
};

export default WatchDashboard;
