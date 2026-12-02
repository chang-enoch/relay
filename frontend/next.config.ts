import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Plain HTML/JS in out/, served from S3 + CloudFront: no Node server to run.
  output: "export",
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
