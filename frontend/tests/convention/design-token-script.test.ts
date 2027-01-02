/**
 * TBD-522: check-design-tokens.sh rejects raw bg-white/bg-black, and the
 * inline `tokens-allow: <class>` marker exempts exactly one class on one
 * line (the MFA QR quiet zone, DESIGN.md "The QR Quiet-Zone Exception") and
 * nothing else.
 *
 * Runs a copy of the real script against a tiny throwaway frontend tree, so
 * the check is exercised on known violations instead of relying on the live
 * tree having none. A later refactor that drops bg-white/bg-black from the
 * pattern, or widens the marker to the whole file, fails here.
 */
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SCRIPT = path.resolve(__dirname, "..", "..", "scripts", "check-design-tokens.sh");
const QR_LINE_MARKED =
  '<div /* tokens-allow: bg-white */ className="flex justify-center rounded-lg bg-white p-4">';
const GLOBALS_CSS = ":root {\n  --theme-bg: #070d18;\n}\n@theme {\n  --color-bg: var(--theme-bg);\n}\n";

function run(files: Record<string, string>): { status: number | null; out: string } {
  const root = mkdtempSync(path.join(tmpdir(), "tbd522-tokens-"));
  try {
    const frontend = path.join(root, "frontend");
    const script = path.join(frontend, "scripts", "check-design-tokens.sh");
    mkdirSync(path.dirname(script), { recursive: true });
    writeFileSync(script, readFileSync(SCRIPT));
    const all: Record<string, string> = {
      "app/globals.css": GLOBALS_CSS,
      "app/clean.tsx": 'export const clean = <div className="bg-modal-scrim" />;\n',
      "app/settings/security/page.tsx": `export const qr = ${QR_LINE_MARKED};\n`,
      ...files,
    };
    for (const dir of ["app", "components", "lib"]) mkdirSync(path.join(frontend, dir), { recursive: true });
    for (const [rel, body] of Object.entries(all)) {
      const target = path.join(frontend, rel);
      mkdirSync(path.dirname(target), { recursive: true });
      writeFileSync(target, body);
    }
    const res = spawnSync("bash", [script], { cwd: frontend, encoding: "utf8" });
    return { status: res.status, out: `${res.stdout ?? ""}${res.stderr ?? ""}` };
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

describe("TBD-522: check-design-tokens.sh raw white/black gate", () => {
  it("passes a clean tree, including the marked QR line", () => {
    const { status, out } = run({});
    expect(status, out).toBe(0);
  });

  it("rejects a fresh bg-white", () => {
    const { status, out } = run({
      "components/Probe.tsx": 'export const p = <div className="bg-white" data-probe="fresh-white" />;\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("fresh-white");
  });

  it("rejects a fresh bg-black, opacity modifier included", () => {
    const { status, out } = run({
      "components/Probe.tsx": 'export const p = <div className="bg-black/30" data-probe="fresh-black" />;\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("fresh-black");
  });

  it("the marker does not exempt the rest of the marked file", () => {
    const { status, out } = run({
      "app/settings/security/page.tsx":
        `export const qr = ${QR_LINE_MARKED};\n` +
        'export const other = <div className="bg-white" data-probe="second-white" />;\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("second-white");
  });

  it("the marker does not exempt another forbidden class on the marked line", () => {
    const { status, out } = run({
      "app/settings/security/page.tsx":
        '<div /* tokens-allow: bg-white */ className="rounded-lg bg-white bg-black p-4">\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("allow marker does not cover every white/black class on this line");
  });

  it("the QR line fails when its marker is removed", () => {
    const { status, out } = run({
      "app/settings/security/page.tsx": '<div className="flex justify-center rounded-lg bg-white p-4">\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("security/page.tsx");
  });

  it("the marker does not exempt the other checks on its line (hex still fails)", () => {
    const { status, out } = run({
      "app/settings/security/page.tsx":
        '<div /* tokens-allow: bg-white */ className="rounded-lg bg-white p-4 text-[#123456]">\n',
    });
    expect(status, out).toBe(1);
    expect(out).toContain("Hard-coded hex literals");
    expect(out).not.toContain("bg-white / bg-black");
  });
});
