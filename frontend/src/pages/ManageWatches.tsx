import React, { useState, useEffect, useRef } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { requestAuthCode, verifyAuthCode, logoutUser, getAuthStatus } from "../services/api";
import { isValidEmail } from "../lib/contacts";
import WatchDashboard from "../components/WatchDashboard";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from "../components/ui/card";
import { toast } from "sonner";
import { Loader2, LogOut, Eye } from "lucide-react";

/** An access code looks like ABC-123 */
const CODE_LENGTH = 7;

/** What was entered in the Watch popup on this device */
const getRememberedEmail = () => localStorage.getItem("universeaty_userEmail") || "";

export const ManageWatches: React.FC = () => {
  const [email, setEmail] = useState(getRememberedEmail);
  const [emailError, setEmailError] = useState("");
  const [token, setToken] = useState("");
  const [step, setStep] = useState<"email" | "code" | "authenticated">("email");
  const [checkingAuth, setCheckingAuth] = useState(true);
  const queryClient = useQueryClient();

  // Check for magic link token or existing session on mount
  useEffect(() => {
    const urlParams = new URLSearchParams(window.location.search);
    const urlToken = urlParams.get("token");
    const urlEmail = urlParams.get("email");

    if (urlToken) {
      // Sanitize magic link token: trim whitespace and normalize to uppercase
      setToken(sanitizeToken(urlToken));
      setEmail(urlEmail ? urlEmail.trim().toLowerCase() : "");
      setStep("code");
      setCheckingAuth(false);
      // Clean up URL
      window.history.replaceState({}, document.title, window.location.pathname + "?view=manage");
    } else {
      // Check if already logged in
      getAuthStatus()
        .then((session) => {
          // A backend from before January 2027 also has sessions without an email
          if (session.email) setStep("authenticated");
        })
        .catch(() => {
          // Not logged in, stay on the first step
        })
        .finally(() => {
          setCheckingAuth(false);
        });
    }
  }, []);

  const requestMutation = useMutation({
    mutationFn: requestAuthCode,
    onSuccess: () => {
      toast.success("Verification code sent to your email!");
      setToken("");
      setStep("code");
    },
    onError: (err: Error) => {
      toast.error(err.message || "Failed to send code");
    },
  });

  const verifyMutation = useMutation({
    mutationFn: verifyAuthCode,
    onSuccess: () => {
      toast.success("Successfully authenticated!");
      queryClient.clear(); // It may be someone else than before
      setStep("authenticated");
    },
    onError: (err: Error) => {
      toast.error(err.message || "Invalid or expired code");
    },
  });

  const logoutMutation = useMutation({
    mutationFn: logoutUser,
    onSuccess: () => {
      toast.success("Logged out");
      setStep("email");
      setEmail(getRememberedEmail());
      setToken("");
      queryClient.clear();
    },
  });

  // Track the last submitted token to prevent infinite submission loops on wrong code entry
  const lastSubmittedTokenRef = useRef("");

  // Reset the last submitted token when the user types/deletes characters so they can retry
  useEffect(() => {
    if (token.length < CODE_LENGTH) {
      lastSubmittedTokenRef.current = "";
    }
  }, [token]);

  // Auto-submit when a full code is entered
  useEffect(() => {
    if (
      token.length === CODE_LENGTH &&
      step === "code" &&
      email &&
      !verifyMutation.isPending &&
      lastSubmittedTokenRef.current !== token
    ) {
      lastSubmittedTokenRef.current = token;
      verifyMutation.mutate({ email: email.trim().toLowerCase(), token });
    }
  }, [token, step, email, verifyMutation]);

  /** Sanitizes a raw token string: trims whitespace, uppercases, and formats as XXX-XXX */
  const sanitizeToken = (raw: string): string => {
    // Strip all whitespace, uppercase
    const clean = raw.replace(/\s/g, "").toUpperCase();
    // Auto-insert dash if not present and length >= 3
    if (clean.length > 3 && !clean.includes("-")) {
      return `${clean.slice(0, 3)}-${clean.slice(3, 6)}`;
    }
    // Remove any extra characters beyond the 7-char XXX-XXX format
    return clean.slice(0, CODE_LENGTH);
  };

  const handleTokenChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const sanitized = sanitizeToken(e.target.value);
    setToken(sanitized);
  };

  const handleRequestCode = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmedEmail = email.trim().toLowerCase();
    if (!isValidEmail(trimmedEmail)) {
      setEmailError("Enter a full email address.");
      return;
    }
    setEmail(trimmedEmail);
    requestMutation.mutate({ email: trimmedEmail });
  };

  const handleVerifyCode = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmedEmail = email.trim().toLowerCase();
    const trimmedToken = token.trim().toUpperCase();
    if (!trimmedEmail) {
      toast.error("Please enter your email to verify.");
      return;
    }
    if (trimmedToken.length < CODE_LENGTH) {
      toast.error("Please enter the full 6-character access code.");
      return;
    }
    lastSubmittedTokenRef.current = trimmedToken;
    verifyMutation.mutate({ email: trimmedEmail, token: trimmedToken });
  };

  if (checkingAuth) {
    return (
      <div className="flex justify-center py-12">
        <Loader2 className="size-6 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (step === "authenticated") {
    return (
      <Card className="gap-0 overflow-hidden border-border/50 bg-card/40 py-0 shadow-sm backdrop-blur-sm sm:gap-0 sm:py-0">
        <CardHeader className="flex flex-col gap-4 border-b border-border/40 pt-5 sm:flex-row sm:items-center sm:justify-between sm:pt-6">
          <div className="space-y-1">
            <CardTitle className="text-xl leading-tight font-bold tracking-tight sm:text-2xl">
              Manage Your Watches
            </CardTitle>
            <CardDescription>View and cancel your active watch requests.</CardDescription>
          </div>
          <Button
            variant="outline"
            onClick={() => logoutMutation.mutate()}
            className="h-11 w-full rounded-lg border-border/50 hover:border-destructive/30 hover:bg-destructive/5 hover:text-destructive sm:h-9 sm:w-auto"
          >
            <LogOut /> Logout
          </Button>
        </CardHeader>
        <CardContent className="space-y-5 py-5 sm:space-y-6 sm:py-6">
          <WatchDashboard />
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="flex justify-center sm:py-8">
      <Card className="w-full max-w-md border-border/50 bg-card/40 shadow-sm backdrop-blur-sm">
        <CardHeader className="justify-items-center pt-1 text-center sm:px-8 sm:pt-2">
          <div className="mb-3 flex size-12 items-center justify-center rounded-xl bg-primary/10 ring-1 ring-primary/20">
            <Eye className="size-6 text-primary" />
          </div>
          <CardTitle className="text-xl leading-tight font-bold tracking-tight sm:text-2xl">
            Manage Watches
          </CardTitle>
          <CardDescription className="leading-relaxed text-balance">
            {step === "email"
              ? "Enter your email to receive a secure access code."
              : "Enter the code sent to your email."}
          </CardDescription>
        </CardHeader>
        <CardContent className="sm:px-8 sm:pb-2">
          {step === "email" ? (
            <form onSubmit={handleRequestCode} className="space-y-5" noValidate>
              <div className="space-y-2">
                <Label htmlFor="email">Email Address</Label>
                <Input
                  id="email"
                  type="email"
                  autoComplete="email"
                  placeholder="your@email.com"
                  value={email}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) => {
                    setEmail(e.target.value);
                    setEmailError("");
                  }}
                  required
                  aria-invalid={!!emailError}
                  aria-describedby={emailError ? "email-error" : undefined}
                  className="h-11 rounded-lg"
                />
                {emailError && (
                  <p
                    id="email-error"
                    role="alert"
                    className="text-xs leading-relaxed text-destructive"
                  >
                    {emailError}
                  </p>
                )}
              </div>
              <Button
                type="submit"
                className="h-11 w-full rounded-lg font-semibold"
                disabled={requestMutation.isPending}
              >
                {requestMutation.isPending ? <Loader2 className="animate-spin" /> : null}
                Send Access Code
              </Button>
            </form>
          ) : (
            <form onSubmit={handleVerifyCode} className="space-y-5">
              <div className="space-y-2">
                <Label htmlFor="email">Confirm Email</Label>
                <Input
                  id="email"
                  type="email"
                  value={email}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) => setEmail(e.target.value)}
                  required
                  className="h-11 rounded-lg disabled:opacity-70"
                  disabled={!!email && requestMutation.isSuccess}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="token">Access Code</Label>
                <Input
                  id="token"
                  type="text"
                  placeholder="XXX-XXX"
                  value={token}
                  onChange={handleTokenChange}
                  onPaste={(e) => {
                    // Handle paste events explicitly to sanitize whitespace
                    e.preventDefault();
                    const pasted = e.clipboardData.getData("text");
                    setToken(sanitizeToken(pasted));
                  }}
                  required
                  className="h-12 rounded-lg text-center font-mono text-xl tracking-[0.2em] uppercase md:text-xl"
                  autoComplete="one-time-code"
                  inputMode="text"
                />
                <p className="text-center text-xs text-balance text-muted-foreground">
                  Paste your code — spaces are removed automatically
                </p>
              </div>
              <p className="rounded-lg border border-border/50 bg-muted/20 px-4 py-3 text-center text-sm leading-relaxed text-pretty text-muted-foreground">
                <span className="font-semibold text-foreground">Can&apos;t find the email?</span>{" "}
                Check your spam folder and mark it as &ldquo;Not spam&rdquo; so you don&apos;t miss
                future seat alerts.
              </p>
              <Button
                type="submit"
                className="h-11 w-full rounded-lg font-semibold"
                disabled={verifyMutation.isPending}
              >
                {verifyMutation.isPending ? <Loader2 className="animate-spin" /> : null}
                Verify Code
              </Button>
              <Button
                variant="link"
                type="button"
                className="-mt-2 -mb-2 h-11 w-full text-muted-foreground"
                onClick={() => setStep("email")}
              >
                Use a different email
              </Button>
            </form>
          )}
        </CardContent>
      </Card>
    </div>
  );
};

export default ManageWatches;
