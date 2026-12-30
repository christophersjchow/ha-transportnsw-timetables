import { copyFile, mkdir, readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = path.join(root, "src/transportnsw-journey-map-card.js");
const outputDirectory = path.resolve(
  root,
  "../custom_components/transportnsw_timetables/frontend",
);
const output = path.join(outputDirectory, "transportnsw-journey-map-card.js");

await mkdir(outputDirectory, { recursive: true });
await copyFile(source, output);

const [sourceText, outputText] = await Promise.all([
  readFile(source, "utf8"),
  readFile(output, "utf8"),
]);

if (sourceText !== outputText) {
  throw new Error("The packaged journey map card differs from its source file");
}

process.stdout.write(`Built ${path.relative(root, output)}\n`);
