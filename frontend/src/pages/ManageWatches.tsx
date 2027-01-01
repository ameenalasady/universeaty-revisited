import React, { useState, useEffect, useRef } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  requestAuthCode,
  verifyAuthCode,
  logoutUser,
  getAuthStatus,
  SignInContact,
} from "../services/api";
import { useTextOptions } from "../hooks/useCourseData";
import { isValidEmail, isValidPhone } from "../lib/contacts";
import WatchDashboard from "../components/WatchDashboard";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from "../components/ui/card";
import { toast } from "sonner";
import { Loader2, LogOut, Eye } from "lucide-react";

const toContact = (value: string): SignInContact =>
  isValidPhone(value) ? { phone: value } : { email: value.toLowerCase() };

/** An emailed code looks like ABC-123, a texted one like 123456. */
const EMAILED_CODE_LENGTH = 7;
const TEXTED_CODE_LENGTH = 6;

export const ManageWatches: React.FC = () => {
  const { data: textOptions, isLoading: isLoadingTextOptions } = useTextOptions();
  const canUsePhone = !!textOptions?.canSignIn;
  // What was entered in the Watch popup on this device
  const [remembered] = useState(() => ({
    email: localStorage.getItem("universeaty_userEmail") || "",
    phone: localStorage.getItem("universeaty_userPhone") || "",
  }));
  // null until something is typed
  const [typedContact, setTypedContact] = useState<string | null>(null);
  const contact = typedContact ?? (remembered.email || (canUsePhone ? remembered.phone : ""));
  const isPhone = isValidPhone(contact);
  const codeLength = isPhone ? TEXTED_CODE_LENGTH : EMAILED_CODE_LENGTH;
  const [contactError, setContactError] = useState("");
  const [token, setToken] = useState("");
  const [step, setStep] = useState<"contact" | "code" | "authenticated">("contact");
  const [checkingAuth, setCheckingAuth] = useState(true);
  const queryClient = useQueryClient();

  // Check for magic link token or existing session on mount
  useEffect(() => {
    const urlParams = new URLSearchParams(window.location.search);
    const urlToken = urlParams.get("token");
    const urlEmail = urlParams.get("email");

    if (urlToken) {
      // Sanitize magic link token: trim whitespace and normalize to uppercase
      setToken(sanitizeEmailedCode(urlToken));
      setTypedContact(urlEmail ? urlEmail.trim().toLowerCase() : "");
      setStep("code");
      setCheckingAuth(false);
      // Clean up URL
      window.history.replaceState({}, document.title, window.location.pathname + "?view=manage");
    } else {
      // Check if already logged in
      getAuthStatus()
        .then(() => {
          setStep("authenticated");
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
    onSuccess: (_, sentTo) => {
      // Nobody is told whether a number has watches, so the next step says only "if"
      if ("email" in sentTo) toast.success("Verification code sent to your email!");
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
      setStep("contact");
      setTypedContact(null);
      setToken("");
      queryClient.clear();
    },
  });

  // Track the last submitted token to prevent infinite submission loops on wrong code entry
  const lastSubmittedTokenRef = useRef("");

  // Reset the last submitted token when the user types/deletes characters so they can retry
  useEffect(() => {
    if (token.length < codeLength) {
      lastSubmittedTokenRef.current = "";
    }
  }, [token, codeLength]);

  // Auto-submit when a full code is entered
  useEffect(() => {
    if (
      token.length === codeLength &&
      step === "code" &&
      contact &&
      !verifyMutation.isPending &&
      lastSubmittedTokenRef.current !== token
    ) {
      lastSubmittedTokenRef.current = token;
      verifyMutation.mutate({ ...toContact(contact.trim()), token });
    }
  }, [token, codeLength, step, contact, verifyMutation]);

  /** Sanitizes a raw token string: trims whitespace, uppercases, and formats as XXX-XXX */
  const sanitizeEmailedCode = (raw: string): string => {
    // Strip all whitespace, uppercase
    const clean = raw.replace(/\s/g, "").toUpperCase();
    // Auto-insert dash if not present and length >= 3
    if (clean.length > 3 && !clean.includes("-")) {
      return `${clean.slice(0, 3)}-${clean.slice(3, 6)}`;
    }
    // Remove any extra characters beyond the 7-char XXX-XXX format
    return clean.slice(0, EMAILED_CODE_LENGTH);
  };

  const sanitizeToken = (raw: string): string =>
    isPhone ? raw.replace(/\D/g, "").slice(0, TEXTED_CODE_LENGTH) : sanitizeEmailedCode(raw);

  const handleTokenChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const sanitized = sanitizeToken(e.target.value);
    setToken(sanitized);
  };

  const handleRequestCode = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = contact.trim();
    if (isPhone && !canUsePhone) {
      setContactError(
        "We can't text codes right now. Enter your email address, or try again later."
      );
    } else if (!isPhone && !isValidEmail(trimmed)) {
      setContactError(
        canUsePhone
          ? "Enter a full email address, or a Canadian phone number with its area code."
          : "Enter a full email address."
      );
    } else {
      setTypedContact(trimmed);
      requestMutation.mutate(toContact(trimmed));
    }
  };

  const handleVerifyCode = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmedContact = contact.trim();
    const trimmedToken = token.trim().toUpperCase();
    if (!trimmedContact) {
      toast.error("Please enter your email to verify.");
      return;
    }
    if (trimmedToken.length < codeLength) {
      toast.error(`Please enter the full 6-${isPhone ? "digit" : "character"} access code.`);
      return;
    }
    lastSubmittedTokenRef.current = trimmedToken;
    verifyMutation.mutate({ ...toContact(trimmedContact), token: trimmedToken });
  };

  if (checkingAuth || (step === "contact" && isLoadingTextOptions)) {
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
            {step === "contact"
              ? `Enter your email${canUsePhone ? " or phone number" : ""} to receive a secure access code.`
              : isPhone
                ? "If this number has watches, we've sent it a code."
                : "Enter the code sent to your email."}
          </CardDescription>
        </CardHeader>
        <CardContent className="sm:px-8 sm:pb-2">
          {step === "contact" ? (
            <form onSubmit={handleRequestCode} className="space-y-5" noValidate>
              <div className="space-y-2">
                <Label htmlFor="contact">
                  {canUsePhone ? "Email or Phone Number" : "Email Address"}
                </Label>
                <Input
                  id="contact"
                  type={canUsePhone ? "text" : "email"}
                  inputMode="email" // letters, digits and @
                  autoComplete={canUsePhone ? "username" : "email"}
                  autoCapitalize="none"
                  spellCheck={false}
                  placeholder={canUsePhone ? "your@email.com or 905 555 0123" : "your@email.com"}
                  value={contact}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) => {
                    setTypedContact(e.target.value);
                    setContactError("");
                  }}
                  required
                  aria-invalid={!!contactError}
                  aria-describedby={contactError ? "contact-error" : undefined}
                  className="h-11 rounded-lg"
                />
                {contactError && (
                  <p
                    id="contact-error"
                    role="alert"
                    className="text-xs leading-relaxed text-destructive"
                  >
                    {contactError}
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
                <Label htmlFor="contact">{isPhone ? "Phone Number" : "Confirm Email"}</Label>
                <Input
                  id="contact"
                  type={isPhone ? "tel" : "email"}
                  value={contact}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) =>
                    setTypedContact(e.target.value)
                  }
                  required
                  className="h-11 rounded-lg disabled:opacity-70"
                  disabled={!!contact && requestMutation.isSuccess}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="token">Access Code</Label>
                <Input
                  id="token"
                  type="text"
                  placeholder={isPhone ? "123456" : "XXX-XXX"}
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
                  inputMode={isPhone ? "numeric" : "text"}
                />
                <p className="text-center text-xs text-balance text-muted-foreground">
                  Paste your code — spaces are removed automatically
                </p>
              </div>
              <p className="rounded-lg border border-border/50 bg-muted/20 px-4 py-3 text-center text-sm leading-relaxed text-pretty text-muted-foreground">
                {isPhone ? (
                  <>
                    <span className="font-semibold text-foreground">No text?</span> Check the
                    number. It has to be on a watch, and it can get only a few codes a day.
                  </>
                ) : (
                  <>
                    <span className="font-semibold text-foreground">
                      Can&apos;t find the email?
                    </span>{" "}
                    Check your spam folder and mark it as &ldquo;Not spam&rdquo; so you don&apos;t
                    miss future seat alerts.
                  </>
                )}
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
                onClick={() => setStep("contact")}
              >
                Use a different email{canUsePhone && " or number"}
              </Button>
            </form>
          )}
        </CardContent>
      </Card>
    </div>
  );
};

export default ManageWatches;
