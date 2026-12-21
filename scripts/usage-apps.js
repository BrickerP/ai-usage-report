ObjC.import('AppKit');

function run(argv) {
  const [action, bundle, owner] = argv;
  const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier(bundle);
  if (action === 'running') return apps.count > 0 ? 'running' : 'stopped';
  if (action !== 'quit-owned' || !owner) throw new Error('Expected quit-owned with an owner ID');

  const shell = Application.currentApplication();
  shell.includeStandardAdditions = true;
  const marker = ' AI_USAGE_REPORT_APP_OWNER=' + owner + ' ';
  const owned = [];
  for (let i = 0; i < apps.count; i++) {
    const app = apps.objectAtIndex(i);
    const pid = Number(app.processIdentifier);
    if (!Number.isInteger(pid) || pid <= 0 || app.isTerminated) continue;

    // Read the marker after resolving the application instance. If Launch Services
    // reused an existing app, its process will not have this run's marker.
    let command;
    try {
      command = shell.doShellScript('LC_ALL=C /bin/ps eww -p ' + pid + ' -o command=');
    } catch (_) {
      continue; // An exited or unreadable process cannot be proven to be ours.
    }
    if ((' ' + command + ' ').includes(marker)) owned.push(app);
  }

  for (const app of owned) {
    if (!app.isTerminated) app.terminate;
  }
  const deadline = Date.now() + 5000;
  while (owned.some(app => !app.isTerminated) && Date.now() < deadline) {
    $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1));
  }
  if (owned.some(app => !app.isTerminated)) throw new Error('Application did not quit');
  return String(owned.length);
}
