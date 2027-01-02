import { useEffect } from "react";
import { useQuery, useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { getSubscription, isPushKnown, syncPush } from "@/lib/push";
import {
  getTerms,
  getCourses,
  getCourseDetails,
  addWatchRequest,
  getCourseStats,
  getSectionHistory,
  getTermbundle,
  getTextWatchLimit,
  getAlertsPaused,
  getPushKey,
  Term,
  CourseDetails,
  WatchRequestPayload,
  WatchResponse,
  WatchBatchRequestPayload,
  WatchBatchResponse,
  CourseStatsResponse,
  SectionHistoryResponse,
  TermbundleData,
  addBatchWatchRequest,
  ApiError,
} from "@/services/api";

// --- Query Hooks ---

export const useTerms = () => {
  return useQuery<Term[], ApiError | Error>({
    queryKey: ["terms"],
    queryFn: getTerms,
    staleTime: 1000 * 60 * 60,
    select: (data) => {
      // Safety check + Sort ascending by ID (oldest first)
      if (!Array.isArray(data)) {
        console.warn("useTerms query resolved with non-array data:", data);
        return [];
      }
      return [...data].sort((a, b) => a.id.localeCompare(b.id));
    },
  });
};

export const useCourses = (termId: string | null | undefined) => {
  return useQuery<string[], ApiError | Error>({
    // Error type can include ApiError
    queryKey: ["courses", termId],
    queryFn: () => getCourses(termId!), // Non-null assertion okay due to 'enabled'
    enabled: !!termId, // Only run query if termId is truthy
    staleTime: 1000 * 60 * 10, // Cache courses for 10 mins per term
    // Assuming getCourses returns [] on no courses, otherwise add safety check here too
  });
};

export const useCourseDetails = (
  termId: string | null | undefined,
  courseCode: string | null | undefined
) => {
  return useQuery<CourseDetails, ApiError | Error>({
    // Error type can include ApiError
    queryKey: ["courseDetails", termId, courseCode],
    queryFn: () => getCourseDetails(termId!, courseCode!), // Non-null assertions okay due to 'enabled'
    enabled: !!termId && !!courseCode, // Only run if both termId and courseCode are truthy
    staleTime: 1000 * 60 * 1, // Cache details for 1 min
    // Assuming getCourseDetails returns {} on no details, otherwise add safety check
  });
};

// --- Mutation Hook ---

/** With the key if the watch should notify this device too */
type WithPushKey<Payload> = Omit<Payload, "push"> & { pushKey?: string | null };

/** The subscription to send with a new watch, which is added whether or not there is one. */
const getWatchSubscription = async (pushKey?: string | null) => {
  if (!pushKey) return undefined;
  try {
    return await getSubscription(pushKey);
  } catch (e) {
    console.warn("Failed to subscribe to notifications:", e);
    toast.warning("This device won't be notified");
  }
};

export const useAddWatchRequest = () => {
  return useMutation<WatchResponse, ApiError | Error, WithPushKey<WatchRequestPayload>>({
    // Error type can include ApiError
    mutationFn: async ({ pushKey, ...payload }) =>
      addWatchRequest({ ...payload, push: await getWatchSubscription(pushKey) }),
  });
};

export const useAddBatchWatchRequest = () => {
  return useMutation<WatchBatchResponse, ApiError | Error, WithPushKey<WatchBatchRequestPayload>>({
    mutationFn: async ({ pushKey, ...payload }) =>
      addBatchWatchRequest({ ...payload, push: await getWatchSubscription(pushKey) }),
  });
};

// --- Stats & History Hooks ---

export const useCourseStats = (
  termId: string | null | undefined,
  courseCode: string | null | undefined,
  hours: number = 72
) => {
  return useQuery<CourseStatsResponse, ApiError | Error>({
    queryKey: ["courseStats", termId, courseCode, hours],
    queryFn: () => getCourseStats(termId!, courseCode!, hours),
    enabled: !!termId && !!courseCode,
    staleTime: 1000 * 60 * 2, // Cache for 2 minutes
    refetchOnWindowFocus: false, // Avoid unnecessary refetches
  });
};

export const useSectionHistory = (
  termId: string | null | undefined,
  courseCode: string | null | undefined,
  sectionKey: string | null | undefined,
  hours: number = 72,
  enabled: boolean = true
) => {
  return useQuery<SectionHistoryResponse, ApiError | Error>({
    queryKey: ["sectionHistory", termId, courseCode, sectionKey, hours],
    queryFn: () => getSectionHistory(termId!, courseCode!, sectionKey!, hours),
    enabled: !!termId && !!courseCode && !!sectionKey && enabled,
    staleTime: 1000 * 60 * 1, // Cache for 1 minute
    refetchOnWindowFocus: false,
  });
};

export const useTextWatchLimit = () => {
  return useQuery<number, Error>({
    queryKey: ["textWatchLimit"],
    queryFn: getTextWatchLimit,
    staleTime: 1000 * 60 * 1,
    retry: false, // Until it is known, only email is offered
  });
};

/** Null as long as it isn't known, and if notifications are off. */
export const usePushKey = (enabled: boolean = true): string | null => {
  const { data } = useQuery<string | null, Error>({
    queryKey: ["pushKey"],
    queryFn: getPushKey,
    retry: false,
    enabled,
  });
  return data ?? null;
};

/** Keeps the notifications of this device working after its browser changed something. */
export const usePushSync = () => {
  const pushKey = usePushKey(isPushKnown());
  useEffect(() => {
    if (pushKey) syncPush(pushKey).catch((e) => console.warn("Failed to sync notifications:", e));
  }, [pushKey]);
};

/** False as long as it isn't known. Hidden tabs don't ask, and catch up when shown again. */
export const useAlertsPaused = (): boolean => {
  const { data, isSuccess } = useQuery<boolean, Error>({
    queryKey: ["alertsPaused"],
    queryFn: getAlertsPaused,
    staleTime: 1000 * 60 * 1,
    refetchInterval: 1000 * 60 * 5,
    refetchOnWindowFocus: true,
  });
  return isSuccess && data;
};

export const useTermbundle = () => {
  return useQuery<TermbundleData, ApiError | Error>({
    queryKey: ["termbundle"],
    queryFn: getTermbundle,
    staleTime: 1000 * 60 * 60, // Cache for 1 hour
    refetchOnWindowFocus: false,
  });
};
