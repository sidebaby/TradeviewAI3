import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "TradeView Pro — Research without guesswork",
  description: "Multi-asset charting, simulation, alerts, and governed AI research.",
};

export default function RootLayout({ children }: Readonly<{children: React.ReactNode}>) {
  return <html lang="en"><body>{children}</body></html>;
}
