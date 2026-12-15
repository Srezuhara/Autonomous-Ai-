/**
 * Build IDs are for the operator, not for the people who use Srezix.
 *
 * A build's folder is named `<app>_<first 8 hex of the build id>`
 * (`todo_cli_e26ef741/`), and that folder shows up in file paths. For a
 * normal user the UI shows `todo_cli/` instead. Admins see everything as it
 * is, and the handoff documents (Reports panel, ZIP) are never filtered: they
 * are the complete record.
 */

// `_` + 8 hex at the end of a folder name, i.e. right before a `/`.
const FOLDER_SUFFIX = /([A-Za-z0-9])_[0-9a-f]{8}(?=\/)/g;
// A full build id (UUID).
const UUID = /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;

export function stripBuildIds(text: string): string {
  return text.replace(FOLDER_SUFFIX, '$1').replace(UUID, '').replace(/ {2,}/g, ' ');
}
