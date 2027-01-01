import React from "react";
import { useMutation } from "@tanstack/react-query";
import { BellOff, CircleCheck, Loader2, Unlink } from "lucide-react";
import { ApiError, stopAlerts } from "../services/api";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "../components/ui/card";

interface StopAlertsProps {
  /** Signed token from the link in the email */
  token: string;
  onViewChange: (view: "home" | "manage") => void;
}

interface Screen {
  icon: React.ReactNode;
  title: string;
  description: string;
}

const START: Screen = {
  icon: <BellOff className="size-6 text-primary" />,
  title: "Stop all alerts?",
  description:
    "This cancels every seat alert set up for your email address, for all courses and terms.",
};

// The server gives the same answer whether or not there was anything to stop, so the
// wording has to be true either way.
const STOPPED: Screen = {
  icon: <CircleCheck className="size-6 text-primary" />,
  title: "Your alerts are stopped",
  description:
    "Nothing is being watched for your email address any more. If you had already stopped your alerts, they are still off.",
};

const EXPIRED: Screen = {
  icon: <Unlink className="size-6 text-primary" />,
  title: "This link has expired",
  description:
    "Use the link in a newer alert email, or open Manage Watches to see and cancel your alerts.",
};

const INVALID: Screen = {
  icon: <Unlink className="size-6 text-primary" />,
  title: "This link doesn't work",
  description:
    "Part of it may be missing. Open it from the email again, or use Manage Watches to see and cancel your alerts.",
};

function getScreen(token: string, isStopped: boolean, error: Error | null): Screen {
  if (isStopped) return STOPPED;
  const status = error instanceof ApiError ? error.status : null;
  if (status === 410) return EXPIRED;
  if (status === 400 || !token) return INVALID;
  return START;
}

export const StopAlerts: React.FC<StopAlertsProps> = ({ token, onViewChange }) => {
  const stopMutation = useMutation({ mutationFn: stopAlerts });
  const screen = getScreen(token, stopMutation.isSuccess, stopMutation.error);

  // Anything other than a bad link may work on a second try
  const isRateLimited = stopMutation.error instanceof ApiError && stopMutation.error.status === 429;

  return (
    <div className="flex justify-center sm:py-8">
      <Card className="w-full max-w-md border-border/50 bg-card/40 shadow-sm backdrop-blur-sm">
        <CardHeader
          className="justify-items-center pt-1 text-center sm:px-8 sm:pt-2"
          aria-live="polite"
        >
          <div className="mb-3 flex size-12 items-center justify-center rounded-xl bg-primary/10 ring-1 ring-primary/20">
            {screen.icon}
          </div>
          <CardTitle className="text-xl leading-tight font-bold tracking-tight sm:text-2xl">
            {screen.title}
          </CardTitle>
          <CardDescription className="leading-relaxed text-balance">
            {screen.description}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5 sm:px-8 sm:pb-2">
          {screen === START && (
            <>
              {stopMutation.isError && (
                <p
                  role="alert"
                  className="rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-center text-sm leading-relaxed text-pretty"
                >
                  {isRateLimited
                    ? "Too many tries. Wait a few minutes, then try again."
                    : "That didn't work. Check your connection, then try again."}
                </p>
              )}
              <Button
                className="h-11 w-full rounded-lg font-semibold"
                onClick={() => stopMutation.mutate(token)}
                disabled={stopMutation.isPending}
              >
                {stopMutation.isPending ? <Loader2 className="animate-spin" /> : null}
                Stop All My Alerts
              </Button>
              <p className="text-center text-sm leading-relaxed text-pretty text-muted-foreground">
                You can set up new watches at any time.
              </p>
              <Button
                variant="link"
                className="-mt-3 -mb-2 h-11 w-full text-muted-foreground"
                onClick={() => onViewChange("manage")}
              >
                Cancel only some instead
              </Button>
            </>
          )}
          {screen === STOPPED && (
            <>
              <p className="text-center text-sm leading-relaxed text-pretty text-muted-foreground">
                You can set up new watches at any time.
              </p>
              <Button
                variant="outline"
                className="h-11 w-full rounded-lg font-semibold"
                onClick={() => onViewChange("home")}
              >
                Search Courses
              </Button>
            </>
          )}
          {(screen === EXPIRED || screen === INVALID) && (
            <Button
              className="h-11 w-full rounded-lg font-semibold"
              onClick={() => onViewChange("manage")}
            >
              Manage Watches
            </Button>
          )}
        </CardContent>
      </Card>
    </div>
  );
};

export default StopAlerts;
