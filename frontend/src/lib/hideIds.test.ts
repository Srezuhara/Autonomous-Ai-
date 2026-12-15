import { describe, it, expect } from 'vitest';
import { stripBuildIds } from './hideIds';

describe('stripBuildIds', () => {
  it('drops the build suffix from a build folder', () => {
    expect(stripBuildIds('todo_cli_e26ef741/todo_cli/main.py')).toBe('todo_cli/todo_cli/main.py');
    expect(stripBuildIds('bhandara_finder_2897ccb2/backend/services.py'))
      .toBe('bhandara_finder/backend/services.py');
  });

  it('drops it wherever the path appears inside a sentence', () => {
    expect(stripBuildIds("ImportError in todo_cli_e26ef741/todo_cli/main.py: no module 'x'"))
      .toBe("ImportError in todo_cli/todo_cli/main.py: no module 'x'");
  });

  it('drops a full build id', () => {
    expect(stripBuildIds('build e26ef741-1234-4abc-9def-0123456789ab failed'))
      .toBe('build failed');
  });

  it('leaves ordinary paths and words alone', () => {
    for (const s of [
      'backend/api/routes.py',
      'src/token_counter.py',
      'tests/test_cli.py',
      'my_app_v2/main.py',
      'the file e26ef741.txt',          // not a folder
      'deadbeef/main.py',               // no underscore before the hex
    ]) {
      expect(stripBuildIds(s)).toBe(s);
    }
  });
});
