const basePath = process.env.NEXT_PUBLIC_BASE_PATH || "";
export default {
  devIndicators: false,
  ...(process.env.NEXT_PUBLIC_DEMO_MODE === "1"
    ? {
        output: "export",
        images: { unoptimized: true },
        basePath,
        assetPrefix: basePath,
      }
    : {}),
};
