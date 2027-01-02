import { useState, useEffect } from "react";
import { Toaster } from "sonner";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { usePushSync } from "@/hooks/useCourseData";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { TooltipProvider } from "@/components/ui/tooltip";
import { GraduationCap } from "lucide-react";

// Import components
import Header from "./components/Header";
import AlertsPausedNotice from "./components/AlertsPausedNotice";
import TermSelector from "./components/TermSelector";
import CourseSelector from "./components/CourseSelector";
import CourseDetailsDisplay from "./components/CourseDetailsDisplay";
import Footer from "./components/Footer";
import ManageWatches from "./pages/ManageWatches";
import StopAlerts from "./pages/StopAlerts";
import { CourseSelectionProvider } from "@/contexts/CourseSelectionContext";

type View = "home" | "manage" | "stop";

function getViewFromUrl(): View {
  const urlParams = new URLSearchParams(window.location.search);
  // Link at the bottom of every seat alert email
  if (urlParams.has("stop")) {
    return "stop";
  }
  if (urlParams.has("token") || urlParams.get("view") === "manage") {
    return "manage";
  }
  return "home";
}

/**
 * === App Component ===
 * Main application shell. Wraps content with context providers.
 */
function App() {
  const isMobile = useMediaQuery("(max-width: 639px)");
  usePushSync();
  const [stopToken] = useState(() => new URLSearchParams(window.location.search).get("stop"));
  const [view, setView] = useState<View>(getViewFromUrl);

  // Sync URL with view state
  useEffect(() => {
    // Keep the link as it is, so the page can be reloaded
    if (view === "stop") return;

    const urlParams = new URLSearchParams(window.location.search);
    if (urlParams.has("stop")) {
      window.history.replaceState({}, "", window.location.pathname);
      urlParams.delete("stop");
    }
    if (view === "manage") {
      if (urlParams.get("view") !== "manage") {
        urlParams.set("view", "manage");
        window.history.replaceState({}, "", `${window.location.pathname}?${urlParams.toString()}`);
      }
    } else {
      if (urlParams.has("view")) {
        urlParams.delete("view");
        const search = urlParams.toString();
        const newUrl = window.location.pathname + (search ? `?${search}` : "");
        window.history.replaceState({}, "", newUrl);
      }
    }
  }, [view]);

  // The Back and Forward buttons
  useEffect(() => {
    const handlePopState = () => setView(getViewFromUrl());
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, []);

  // For a link further down the page: Back returns to the search, as with any link
  const followManageLink = () => {
    window.history.pushState({}, "", "?view=manage");
    setView("manage");
  };

  return (
    <TooltipProvider>
      <CourseSelectionProvider>
        <div className="mx-auto flex min-h-[100dvh] w-full max-w-5xl flex-col px-4 pt-[env(safe-area-inset-top)] sm:px-6 lg:px-8">
          <Toaster
            richColors
            position={isMobile ? "top-center" : "top-right"}
            // Below the status bar when it is opened from the Home Screen of an iPhone
            mobileOffset={{ top: "calc(1rem + env(safe-area-inset-top))" }}
            theme="system"
            closeButton
          />
          <Header currentView={view} onViewChange={setView} />
          {view !== "stop" && <AlertsPausedNotice />}

          <main className="flex-grow py-6 sm:py-8">
            {view === "stop" ? (
              <StopAlerts token={stopToken ?? ""} onViewChange={setView} />
            ) : view === "home" ? (
              <div className="space-y-6">
                <Card className="border-border/50 bg-card/40 shadow-sm backdrop-blur-sm">
                  <CardHeader>
                    <div className="flex items-center gap-3">
                      <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary ring-1 ring-primary/20">
                        <GraduationCap className="size-5" />
                      </span>
                      <div className="flex flex-col gap-1">
                        <CardTitle className="text-lg leading-tight">Course Selection</CardTitle>
                        <CardDescription>
                          Choose a term, then pick the course you're interested in.
                        </CardDescription>
                      </div>
                    </div>
                  </CardHeader>
                  <CardContent className="grid grid-cols-1 gap-4 sm:grid-cols-2 sm:gap-6">
                    <TermSelector />
                    <CourseSelector />
                  </CardContent>
                </Card>

                <CourseDetailsDisplay onManage={followManageLink} />
              </div>
            ) : (
              <ManageWatches />
            )}
          </main>

          <Footer />
        </div>
      </CourseSelectionProvider>
    </TooltipProvider>
  );
}

export default App;
