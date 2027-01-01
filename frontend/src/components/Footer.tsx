import React from "react";
import { Coffee, Github, Signal } from "lucide-react";

const links = [
  {
    href: "https://ko-fi.com/ameenalasady",
    label: "Support on Ko-fi",
    icon: Coffee,
  },
  {
    href: "https://github.com/ameenalasady/universeaty-revisited",
    label: "View on GitHub",
    icon: Github,
  },
  {
    href: "https://stats.uptimerobot.com/CmsUh6hffi",
    label: "Service Status",
    icon: Signal,
  },
];

export const Footer: React.FC = () => {
  return (
    <footer className="mt-auto border-t border-border/40 pt-6 pb-[calc(1.5rem+env(safe-area-inset-bottom))]">
      <nav className="grid grid-cols-3 sm:flex sm:items-center sm:justify-center sm:gap-2">
        {links.map(({ href, label, icon: Icon }) => (
          <a
            key={href}
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="flex flex-col items-center gap-1.5 rounded-lg py-2 text-xs font-medium whitespace-nowrap text-muted-foreground transition-colors hover:bg-muted/40 hover:text-foreground sm:h-9 sm:flex-row sm:px-3 sm:py-0 sm:text-sm"
          >
            <Icon className="size-4" />
            {label}
          </a>
        ))}
      </nav>
      <p className="mt-3 text-center text-[11px] text-balance text-muted-foreground/60">
        Free &amp; open-source course seat monitoring for McMaster University
      </p>
    </footer>
  );
};

export default Footer;
