import type { CSSProperties } from "react";

function luminance(rgb: number[]) {
  const linear = rgb.map((value) => {
    const channel = value / 255;
    return channel <= 0.04045
      ? channel / 12.92
      : ((channel + 0.055) / 1.055) ** 2.4;
  });
  return linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722;
}

export function companyTheme(accent: string): CSSProperties {
  if (!/^#[0-9a-f]{6}$/i.test(accent)) accent = "#176b5b";
  const rgb = [1, 3, 5].map((offset) =>
    parseInt(accent.slice(offset, offset + 2), 16),
  );
  const foreground = luminance(rgb) > 0.179 ? "#000000" : "#ffffff";
  let text = [...rgb];
  while (luminance(text) > 0.12)
    text = text.map((value) => Math.floor(value * 0.85));
  const accessibleText =
    "#" + text.map((value) => value.toString(16).padStart(2, "0")).join("");
  return {
    "--accent": accent,
    "--accent-foreground": foreground,
    "--accent-text": accessibleText,
  } as CSSProperties;
}
