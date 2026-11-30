import type { Metadata, Viewport } from "next";
import { GeistMono } from "geist/font/mono";
import { GeistSans } from "geist/font/sans";
import type { ReactNode } from "react";

import "./globals.css";

// Fonts are packaged with the app (next/font/local); the build never contacts Google.
export const metadata: Metadata = {
  title: "Foundry telemetry",
  description: "Read-only telemetry dashboard.",
  applicationName: "Foundry telemetry",
  robots: {
    index: false,
    follow: false,
    nocache: true,
    googleBot: { index: false, follow: false, noimageindex: true },
  },
  referrer: "no-referrer",
};

export const viewport: Viewport = {
  themeColor: "#181817",
  colorScheme: "dark",
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={`${GeistSans.variable} ${GeistMono.variable}`}>
      <body className="bg-[#181817] text-[#f4f4f0] antialiased">{children}</body>
    </html>
  );
}
