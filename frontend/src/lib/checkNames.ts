/**
 * Plain names for the verification checks, for people rather than the pipeline.
 *
 * The record keys (`runtime_smoke`, `generated_tests`, …) are what the backend
 * stores and what the badges used to print verbatim; the 2026-12 critique
 * flagged them as jargon (F9). This is the one place that turns a key into
 * words, so the landing page, Explore and later the app pages say the same
 * thing about the same check.
 *
 * `proves` is what a pass actually establishes, phrased so it never claims
 * more than the check does.
 */
/** The eight checks that run the app, mirroring `EXECUTING_CHECKS` in tools/verification.py. */
export const EXECUTING = [
  'runtime_smoke', 'static_smoke', 'cli_smoke', 'package_smoke',
  'streamlit_smoke', 'dash_smoke', 'spa_smoke', 'generated_tests',
] as const;

export interface CheckName {
  name: string;
  proves: string;
  /** For a check that runs the app: the kind of build it runs on. */
  applies?: string;
}

export const CHECK_NAMES: Record<string, CheckName> = {
  runtime_smoke:    { name: 'Starts and answers',       proves: 'The app is started and every route it declares is called.', applies: 'Web APIs' },
  static_smoke:     { name: 'Pages load',               proves: 'The page is served over HTTP and its files are fetched.', applies: 'Web pages' },
  cli_smoke:        { name: 'Command runs',             proves: 'Each command is run, with its help and its subcommands.', applies: 'CLI tools' },
  package_smoke:    { name: 'Library imports',          proves: 'The package is imported the way a user would import it.', applies: 'Libraries' },
  streamlit_smoke:  { name: 'Streamlit app runs',       proves: 'Each Streamlit script is run to the end.', applies: 'Streamlit' },
  dash_smoke:       { name: 'Dash callbacks fire',      proves: 'The Dash app is loaded and its callbacks are fired.', applies: 'Dash' },
  spa_smoke:        { name: 'React page renders',       proves: 'The React app is built and opened in a real browser.', applies: 'React' },
  generated_tests:  { name: 'Generated tests',          proves: 'The test suite shipped with the app is run.', applies: 'With tests' },
  feature_coverage: { name: 'Planned features present', proves: 'Every feature in the plan has code behind it.' },
  web_assets:       { name: 'Page files linked',        proves: 'Every script and stylesheet a page names exists.' },
  route_presence:   { name: 'API routes present',       proves: 'Every route the plan names is defined.' },
  sql_schema:       { name: 'Database schema',          proves: 'Every table the code uses is created.' },
  schema_attr:      { name: 'Data fields match',        proves: 'The code only reads fields its models define.' },
  module_ref:       { name: 'Imports resolve',          proves: 'Every module the code imports exists.' },
  call_arity:       { name: 'Calls match',              proves: 'Functions are called with the arguments they take.' },
  await_sync:       { name: 'Async used correctly',     proves: 'Nothing awaits a function that cannot be awaited.' },
  dead_events:      { name: 'Buttons wired',            proves: 'Every button handler the page names exists.' },
  undeclared_route: { name: 'Called routes exist',      proves: 'Every API route the page calls is defined.' },
  removed_api:      { name: 'No removed APIs',          proves: 'The code calls no function its library has removed.' },
};

/** `runtime_smoke` → "Starts and answers"; an unknown key reads as words, not as code. */
export function checkName(key: string): string {
  const known = CHECK_NAMES[key];
  if (known) return known.name;
  const words = key.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}
