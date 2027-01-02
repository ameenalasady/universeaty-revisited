/* eslint-disable @typescript-eslint/no-explicit-any */
// src/services/api.ts

/**
 * === API Base URL Configuration ===
 * Retrieves the base URL for the backend API from environment variables.
 * Vite uses `import.meta.env.VITE_` prefix for environment variables
 * exposed to the client-side code. This allows configuring the API endpoint
 * differently for development and production environments.
 */
export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL;

/**
 * === Type Definitions ===
 * Defines TypeScript interfaces to structure the data expected from and
 * sent to the API endpoints. This provides type safety and improves
 * code clarity and maintainability.
 * - Term: Represents an academic term with an ID and name.
 * - CourseDetailsSection: Describes a single section (LEC, LAB, etc.) within a course.
 * - CourseDetails: Represents the structure of course details, mapping block types to arrays of sections.
 * - WatchRequestPayload: Defines the structure of the data sent when adding a watch request.
 * - WatchResponse: Defines the expected structure of the response after adding a watch request (can contain a success message or an error).
 */
export interface Term {
  id: string;
  name: string;
  finished?: boolean; // The term is over and can't be watched. Missing from older backends.
}

export interface TimeblockInfo {
  day: number;
  day_name: string;
  start: string;
  end: string;
  start_minutes: number;
  end_minutes: number;
}

export interface ReservedCap {
  d1: number;
  cap: number;
  seq: number;
  desc: string;
}

export interface CourseDetailsSection {
  block_type: string;
  key: string;
  open_seats: number;
  total_seats: number;
  section: string;
  // Extended fields (optional for backward compat)
  teacher?: string;
  location?: string;
  credits?: number;
  waitlist_size?: number;
  waitlist_count?: number;
  is_full?: boolean;
  timeblocks?: TimeblockInfo[];
  attrs?: Record<string, string[]>;
  reserved_caps?: ReservedCap[];
}

export interface CourseOffering {
  title: string;
  description: string;
  credits: number;
  academic_group: string;
  academic_career: string;
  instructor: string;
  combinations: string[][];
}

export interface CourseDetails {
  [blockType: string]: CourseDetailsSection[] | CourseOffering | undefined;
  offering?: CourseOffering;
}

/** Whom to alert */
export interface WatchContacts {
  email: string;
  /**
   * Send only if the person entered it to get texts: it is recorded as their consent.
   * Empty if it was left out, undefined if it wasn't asked for.
   */
  phone?: string;
}

/** What it takes to add a watch, apart from the sections */
interface WatchPayload extends WatchContacts {
  /** The device to notify as well. Older backends ignore it. */
  push?: PushSubscription;
}

export interface WatchRequestPayload extends WatchPayload {
  term_id: string;
  course_code: string;
  section_key: string;
}

export interface WatchResponse {
  message?: string; // Optional success message
  // error?: string; // No longer needed here if we throw errors
}

export interface WatchBatchRequestPayload extends WatchPayload {
  term_id: string;
  course_code: string;
  section_keys: string[];
}

export interface WatchBatchResponse {
  message?: string;
  details?: string[];
  request_ids?: number[];
}

/**
 * === Custom API Error Class ===
 * Extends the native Error class to include HTTP status and original error data.
 */
export class ApiError extends Error {
  status: number;
  data: any;

  constructor(message: string, status: number, data: any) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data;
    // Set the prototype explicitly for TypeScript compilation targets < ES6
    Object.setPrototypeOf(this, ApiError.prototype);
  }
}

/**
 * === Generic Response Handler ===
 * A helper function to process the Response object from `fetch` requests.
 * It checks if the response status indicates success (`response.ok`).
 * If successful, it parses the JSON body and returns it.
 * If not successful, it attempts to parse the error details from the JSON body,
 * logs the error, and throws a structured ApiError object containing the message,
 * status code, and original error data for better error handling upstream.
 * Includes a fallback if the error response body is not valid JSON.
 *
 * @template T The expected type of the successful JSON response.
 * @param {Response} response The raw Response object from a fetch call.
 * @returns {Promise<T>} A promise resolving to the parsed JSON data of type T.
 * @throws {ApiError} Throws an ApiError if the response status is not OK, attaching status and data.
 */
async function handleResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    // Try to parse error details, provide fallback if parsing fails
    const errorData = await response.json().catch(() => ({
      error: `HTTP error! status: ${response.status} ${response.statusText}`,
    }));
    console.error("API Error Response:", errorData);

    // Create and throw a structured ApiError object
    throw new ApiError(
      errorData.error || `HTTP error! status: ${response.status}`,
      response.status,
      errorData
    );
  }
  // If response is OK, parse and return JSON body
  return response.json() as Promise<T>;
}

/**
 * === API Function: Get API Health ===
 * Fetches the health status from the `/health` endpoint of the backend API.
 * Uses the generic `handleResponse` to process the result.
 *
 * @returns {Promise<{ status: string }>} A promise resolving to an object containing the API health status.
 */
export const getApiHealth = async (): Promise<{ status: string }> => {
  const response = await fetch(`${API_BASE_URL}/health`);
  return handleResponse<{ status: string }>(response);
};

/**
 * === API Function: Get Terms ===
 * Fetches the list of available academic terms from the `/terms` endpoint.
 * Uses the generic `handleResponse` to process the result.
 *
 * @returns {Promise<Term[]>} A promise resolving to an array of Term objects.
 */
export const getTerms = async (): Promise<Term[]> => {
  const response = await fetch(`${API_BASE_URL}/terms`);
  return handleResponse<Term[]>(response);
};

// === Termbundle ===

export interface TermbundleData {
  academic_groups: Record<string, string>;
  course_attributes: Record<
    string,
    { name: string; description: string; values?: Record<string, string> }
  >;
  holiday_schedules: Record<string, Record<string, string>>;
}

export const getTermbundle = async (): Promise<TermbundleData> => {
  const response = await fetch(`${API_BASE_URL}/termbundle`);
  return handleResponse<TermbundleData>(response);
};

/**
 * === API Function: Get Courses ===
 * Fetches the list of course codes for a specific term from the `/terms/{termId}/courses` endpoint.
 * Handles a specific case where the backend might return 404 if the course list
 * for a term isn't ready yet, returning an empty array instead of throwing an error.
 * Uses the generic `handleResponse` for other successful or error responses.
 *
 * @param {string} termId The ID of the term for which to fetch courses.
 * @returns {Promise<string[]>} A promise resolving to an array of course code strings.
 */
export const getCourses = async (termId: string): Promise<string[]> => {
  // fetch URL
  const response = await fetch(`${API_BASE_URL}/terms/${termId}/courses`);
  // Special handling for 404, which might mean data isn't ready yet
  if (response.status === 404) {
    console.warn(`Course list for term ${termId} not found or not ready.`);
    return []; // Return empty array, let UI decide how to handle
  }
  // For other statuses (200 OK or other errors, including 503), use handleResponse
  // If 503 occurs, handleResponse will throw an error.
  return handleResponse<string[]>(response);
};

/**
 * === API Function: Get Course Details ===
 * Fetches detailed section information for a specific course within a given term
 * from the `/terms/{termId}/courses/{courseCode}` endpoint. // Updated endpoint path
 * URL-encodes the `courseCode` to handle potential spaces or special characters.
 * Handles a specific case where 404 means the course/details don't exist, returning
 * an empty object instead of throwing an error.
 * Uses the generic `handleResponse` for other successful or error responses.
 *
 * @param {string} termId The ID of the term.
 * @param {string} courseCode The course code (e.g., "COMPSCI 1JC3").
 * @returns {Promise<CourseDetails>} A promise resolving to a CourseDetails object.
 */
export const getCourseDetails = async (
  termId: string,
  courseCode: string
): Promise<CourseDetails> => {
  const encodedCourseCode = encodeURIComponent(courseCode); // Ensure code is safe for URL
  // Updated fetch URL to match RESTful structure
  const response = await fetch(`${API_BASE_URL}/terms/${termId}/courses/${encodedCourseCode}`);
  // Special handling for 404 (term/course/details not found)
  if (response.status === 404) {
    console.warn(`Details for course ${courseCode} in term ${termId} not found (404).`);
    return {}; // Return empty object signifies not found
  }
  // For other statuses (200 OK or other errors, including 503), use handleResponse
  // If 503 occurs, handleResponse will throw an error.
  return handleResponse<CourseDetails>(response);
};

/**
 * === API Function: Add Watch Request ===
 * Sends a POST request to the `/watch` endpoint to add a new course watch request.
 * Includes the payload (email, maybe a phone number, term, course, section key) in the request body as JSON.
 * This function will now throw an error on failure, to be caught by React Query's `useMutation`.
 * It returns a `WatchResponse` object containing a `message` on success.
 * It also includes a try-catch block for network errors during the fetch itself,
 * which will also be re-thrown.
 *
 * @param {WatchRequestPayload} payload The data for the watch request.
 * @returns {Promise<WatchResponse>} A promise resolving to a WatchResponse object indicating success.
 * @throws {Error} Throws an error if the API call fails or a network error occurs.
 */
export const addWatchRequest = async (payload: WatchRequestPayload): Promise<WatchResponse> => {
  try {
    const response = await fetch(`${API_BASE_URL}/watch`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload), // Send data as JSON string
    });

    // Handle non-successful responses (e.g., 400, 409, 500, 503)
    // This now uses handleResponse which throws an ApiError
    if (!response.ok) {
      // Try to parse the error message from the JSON response body
      const errorData = await response.json().catch(() => ({
        error: `Request failed with status ${response.status} ${response.statusText}`, // Fallback if body isn't JSON
      }));
      // Throw an error that can be caught by useMutation's onError
      // Note: handleResponse could be used here too if we didn't have the outer try-catch
      // for network errors. For consistency, we could refactor to always use handleResponse.
      // However, the current specific error message might be slightly different.
      // For now, we keep the direct error throwing for this specific case,
      // but ensure the error message is extracted similarly.
      throw new ApiError(
        errorData.error || `Request failed with status ${response.status}`,
        response.status,
        errorData
      );
    }
    // Handle successful responses (e.g., 201 Created)
    // Expecting { message: "..." } from backend on success
    return (await response.json()) as WatchResponse;
  } catch (error) {
    // Handle network errors or other exceptions during the fetch operation
    // and re-throw them so useMutation's onError can catch them.
    console.error("Network or other error during watch request:", error);
    if (error instanceof Error) {
      // This will also catch ApiError
      throw error; // Re-throw the original error
    } else {
      // Fallback for unknown error types
      throw new Error("An unknown error occurred during the watch request.");
    }
  }
};

/**
 * === API Function: Add Batch Watch Request ===
 * Sends a POST request to the `/watch/batch` endpoint.
 *
 * @param {WatchBatchRequestPayload} payload The data for the batch watch request.
 * @returns {Promise<WatchBatchResponse>} A promise resolving to a WatchBatchResponse.
 * @throws {Error} Throws an error if the API call fails or a network error occurs.
 */
export const addBatchWatchRequest = async (
  payload: WatchBatchRequestPayload
): Promise<WatchBatchResponse> => {
  try {
    const response = await fetch(`${API_BASE_URL}/watch/batch`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({
        error: `Request failed with status ${response.status} ${response.statusText}`,
      }));
      throw new ApiError(
        errorData.error || `Request failed with status ${response.status}`,
        response.status,
        errorData
      );
    }
    return (await response.json()) as WatchBatchResponse;
  } catch (error) {
    console.error("Network or other error during batch watch request:", error);
    if (error instanceof Error) {
      throw error;
    } else {
      throw new Error("An unknown error occurred during the batch watch request.");
    }
  }
};

// === Seat History & Stats Types ===

export interface SeatSnapshot {
  open_seats: number;
  total_seats: number;
  waitlist_size?: number;
  recorded_at: string;
}

export interface SectionStats {
  total_snapshots: number;
  times_opened: number;
  max_open_seats: number;
  last_opened_at: string | null;
  last_waitlist_size?: number | null;
}

export interface MostWatchedSection {
  section_key: string;
  section_display: string;
  request_count: number;
}

export interface CourseRequestStats {
  total_requests: number;
  active_requests: number;
  requests_last_24h: number;
  requests_last_7d: number;
  most_watched_sections: MostWatchedSection[];
}

export interface SectionHistoryData {
  history: SeatSnapshot[];
  stats: SectionStats;
}

export interface CourseStatsResponse {
  request_stats: CourseRequestStats;
  sections: Record<string, SectionHistoryData>;
  hours: number;
}

export interface SectionHistoryResponse {
  history: SeatSnapshot[];
  stats: SectionStats;
  hours: number;
}

// === API Functions: Stats & History ===

/**
 * Fetches combined course-level request statistics and per-section history data.
 */
export const getCourseStats = async (
  termId: string,
  courseCode: string,
  hours: number = 72
): Promise<CourseStatsResponse> => {
  const encodedCourseCode = encodeURIComponent(courseCode);
  const response = await fetch(
    `${API_BASE_URL}/terms/${termId}/courses/${encodedCourseCode}/stats?hours=${hours}`
  );
  return handleResponse<CourseStatsResponse>(response);
};

/**
 * Fetches seat availability history and stats for a specific section.
 */
export const getSectionHistory = async (
  termId: string,
  courseCode: string,
  sectionKey: string,
  hours: number = 72
): Promise<SectionHistoryResponse> => {
  const encodedCourseCode = encodeURIComponent(courseCode);
  const encodedSectionKey = encodeURIComponent(sectionKey);
  const response = await fetch(
    `${API_BASE_URL}/terms/${termId}/courses/${encodedCourseCode}/sections/${encodedSectionKey}/history?hours=${hours}`
  );
  return handleResponse<SectionHistoryResponse>(response);
};

// === Authentication & User Watch Management ===

export interface AuthRequestPayload {
  email: string;
}

export interface AuthVerifyPayload {
  email: string;
  token: string;
}

export interface AuthResponse {
  message: string;
}

export interface UserWatch {
  id: number;
  term_id: string;
  course_code: string;
  section_key: string;
  section_display: string;
  status: string;
  created_at: string;
  notified_at: string | null;
  phone_digits?: string | null; // Last digits of the number it also texts
}

export const requestAuthCode = async (payload: AuthRequestPayload): Promise<AuthResponse> => {
  const response = await fetch(`${API_BASE_URL}/auth/request`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return handleResponse<AuthResponse>(response);
};

export const getAuthStatus = async (): Promise<{ email: string }> => {
  const response = await fetch(`${API_BASE_URL}/auth/status`, {
    method: "GET",
    credentials: "include",
  });
  return handleResponse<{ email: string }>(response);
};

export const verifyAuthCode = async (payload: AuthVerifyPayload): Promise<AuthResponse> => {
  const response = await fetch(`${API_BASE_URL}/auth/verify`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    credentials: "include", // Needed to receive the HTTPOnly cookie
  });
  return handleResponse<AuthResponse>(response);
};

export const logoutUser = async (): Promise<AuthResponse> => {
  const response = await fetch(`${API_BASE_URL}/auth/logout`, {
    method: "POST",
    credentials: "include", // Needed to send and clear the HTTPOnly cookie
  });
  return handleResponse<AuthResponse>(response);
};

export const getUserWatches = async (): Promise<UserWatch[]> => {
  const response = await fetch(`${API_BASE_URL}/user/watches`, {
    method: "GET",
    credentials: "include", // Needed to send the HTTPOnly cookie
  });
  return handleResponse<UserWatch[]>(response);
};

export const cancelUserWatch = async (requestId: number): Promise<{ message: string }> => {
  const response = await fetch(`${API_BASE_URL}/user/watches/${requestId}`, {
    method: "DELETE",
    credentials: "include", // Needed to send the HTTPOnly cookie
  });
  return handleResponse<{ message: string }>(response);
};

/**
 * Cancels every pending watch for the address the token was made for. The token comes
 * from the link in a seat alert email, so no login is needed.
 */
export const stopAlerts = async (token: string): Promise<{ message: string }> => {
  const response = await fetch(`${API_BASE_URL}/alerts/stop`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  return handleResponse<{ message: string }>(response);
};

// === Seat Alert Status ===

/**
 * Whether seat alerts are paused because the email sending limit is reached.
 * Throws if that isn't known, for example with an older backend without this endpoint.
 */
export const getAlertsPaused = async (): Promise<boolean> => {
  const response = await fetch(`${API_BASE_URL}/alerts/status`);
  if (!response.ok) throw new Error(`Alert status: ${response.status}`);
  const { paused } = await response.json();
  return paused === true;
};

// === Text Message Alerts ===

/**
 * How many active watches can have the same phone number, or 0 if texts aren't available.
 * An older backend doesn't have this endpoint.
 */
export const getTextWatchLimit = async (): Promise<number> => {
  const response = await fetch(`${API_BASE_URL}/sms`);
  if (!response.ok) return 0;
  const { available, watch_limit } = await response.json();
  return available === true ? watch_limit : 0;
};

/** Deletes the phone number from all of the user's watches, which go on by email. */
export const stopTexts = async (): Promise<{ message: string }> => {
  const response = await fetch(`${API_BASE_URL}/user/sms`, {
    method: "DELETE",
    credentials: "include", // Needed to send the HTTPOnly cookie
  });
  return handleResponse<{ message: string }>(response);
};

// === Browser Notifications ===

/**
 * The key that browsers need to subscribe to notifications, or null if they are off.
 * An older backend doesn't have this endpoint.
 */
export const getPushKey = async (): Promise<string | null> => {
  const response = await fetch(`${API_BASE_URL}/push`);
  if (!response.ok) return null;
  return (await response.json()).public_key ?? null;
};

/**
 * Turns notifications on a device on or off for all of the user's active watches, or only
 * asks if `enabled` is left out.
 *
 * @returns The IDs of the active watches that notify the device now.
 */
export const setDeviceWatches = async (
  subscription: PushSubscription,
  enabled?: boolean
): Promise<number[]> => {
  const response = await fetch(`${API_BASE_URL}/user/push`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ subscription, enabled }),
    credentials: "include", // Needed to send the HTTPOnly cookie
  });
  return (await handleResponse<{ request_ids: number[] }>(response)).request_ids;
};

/** Moves the notifications of this device to the new subscription its browser made. */
export const changePushSubscription = async (
  oldEndpoint: string,
  subscription: PushSubscription
): Promise<void> => {
  const response = await fetch(`${API_BASE_URL}/push/change`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ old_endpoint: oldEndpoint, subscription }),
  });
  await handleResponse<{ message: string }>(response);
};
