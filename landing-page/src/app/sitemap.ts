import type { MetadataRoute } from "next";

const LAST_MODIFIED = new Date("2026-12-12T00:00:00.000Z");

export default function sitemap(): MetadataRoute.Sitemap {
  return [
    {
      url: "https://sidefx.harlo.dev",
      lastModified: LAST_MODIFIED,
      changeFrequency: "weekly",
      priority: 1,
    },
    {
      url: "https://sidefx.harlo.dev/compare",
      lastModified: LAST_MODIFIED,
      changeFrequency: "weekly",
      priority: 0.85,
    },
  ];
}
