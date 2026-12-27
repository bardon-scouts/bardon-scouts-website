"""Open or reopen issues for recurring tasks that are due today, or were missed in the last few days.

Reads .github/recurring-tasks.yml. For each task due today (Brisbane time):
- no issue yet: create one with the task's labels plus `recurring`, and set its Stage to the
  task's `stage` where it gives one other than Build
- issue closed: set its description to the task's `body` where it differs, as the list may have
  changed since it was last open (lvlup-labs/lvluplabs_operations#624), reopen it, reset its
  labels (and its Stage to the task's `stage`, else Build, where it has one) and comment that
  it's due again. Its title is left, as people rename these issues. One closed today that was already opened
  for today's due date (by an earlier run today) is done, and left closed
  (lvlup-labs/lvluplabs_operations#607)
- issue open: leave it, so a missed occurrence is only done once

A task due in the CATCH_UP_DAYS days before today whose occurrence wasn't opened, as GitHub
started that day's run after midnight or not at all, is opened now in the same way
(lvlup-labs/lvluplabs_operations#553). A closed issue is reopened for it only if it was closed by
the due day (one closed after it was open that day, so a run then would have left it) and last
opened for an earlier due date (its latest "Due again on" comment, else the day it was created);
its comment then says "Due again on" the missed date, so the overdue check counts from that date.
An issue whose comments can't be read is left for the next run.

GitHub's issue list shows a new issue only after a few seconds, so after creating issues the
script waits until they're listed. A run started after this one ends then finds them.

Then, every day, it checks each task was done on time (lvlup-labs/lvluplabs_operations#420).
A task's issue that is still open at a working stage once the grace period after its due date
has passed (daily: when it falls due again; weekly: 1 day; every few weeks and monthly: 3 days;
quarterly and yearly: 7 days) is overdue: it gets the `overdue` label and one comment that @mentions the
people in the task list's `notify` (else the Company Director), naming the task, project,
owning role, due date and what's missing. Done means closed, or handed to the owner (Stage
Question, Design review, Build review (Review before lvlup-labs/lvluplabs_operations#638) or Done, or the
needs-review or needs-design-review label). The label comes off once it's done, and
a reopened issue starts without it. A notice already posted for the occurrence (found by its
mark) isn't posted again. A paused project (`paused` in .claude/lvlup-workflow.json) is
reported as paused, not overdue. Nor is an approved release waiting for its project's release time
(`release_time` in the same file as pushed to the working branch, lvlup-labs/lvluplabs_operations#732),
until a day after the first night it could have gone out. A check that fails is reported and the others still run; the
run then exits with an error.

A task's `stage` (such as Question, for a task that goes to the owner first,
lvlup-labs/lvluplabs_operations#429) needs the Stage issue field. The run's token can't list the
organisation's fields, so the field's id is given in STAGE_FIELD_ID, as a new issue has no Stage
to read it from.

Usage: python recurring_tasks.py [--dry-run] [--date YYYY-MM-DD] [--tasks FILE] [--repo OWNER/NAME]
                                 [--config FILE]

Shared by the lvlup-workflow plugin, which keeps each project's copy up to date.
Change it in the plugin, not in a project.
"""

import argparse
import calendar
import datetime
import json
import os
import re
import subprocess
import sys
import time

BRISBANE = datetime.timezone(datetime.timedelta(hours=10))  # no daylight saving
WAIT_SECONDS = 60
WAIT_INTERVAL = 3
LABEL = "recurring"
ISSUE_LIMIT = 1000  # the most GitHub's search gives, which gh uses for a list by label: more is no help
OVERDUE_LABEL = "overdue"
OVERDUE_COLOUR = "B60205"
OVERDUE_DESCRIPTION = "Past its target date, or a recurring task not done on time"
# live-session too: a step the last occurrence waited on isn't the next one's (lvlup-labs/lvluplabs_operations#510),
# and waiting: where stages are labels, the task would reopen at Waiting (lvlup-labs/lvluplabs_operations#627),
# as it would at Design review with needs-design-review (lvlup-labs/lvluplabs_operations#638)
RESET_LABELS = ("needs-review", "needs-design-review", "blocked", OVERDUE_LABEL, "live-session", "waiting")
# Days after the due date before an open task is overdue. A daily task is overdue when it
# falls due again with its issue still open.
GRACE_DAYS = {"daily": 1, "weekly": 1, "monthly": 3, "quarterly": 7, "yearly": 7}
WEEKS_GRACE_DAYS = 3  # every few weeks: as monthly
MAX_WEEKS = 52  # within the look back for the last due date
LOOK_BACK_DAYS = 400  # enough to find a yearly task's last due date
# How many days back a run opens an occurrence that wasn't opened: a run GitHub starts after
# midnight, or a day or two of runs it skips (lvlup-labs/lvluplabs_operations#553)
CATCH_UP_DAYS = 3
HANDED_OVER = ("Review", "Build review", "Design review", "Question", "Done")
# Waiting on someone outside the company: not overdue, as it can't be done yet; the stuck issues
# check hands it to the owner on its check date (lvlup-labs/lvluplabs_operations#603)
WAITING = "Waiting"
WAITING_LABEL = "waiting"
REVIEW_LABEL = "needs-review"
DESIGN_REVIEW_LABEL = "needs-design-review"
MANUAL_LABEL = "manual"
CONFIG_FILE = os.path.join(".claude", "lvlup-workflow.json")
# As queue.py: a role with its own label takes the Build issues with that label
ROLE_LABELS = {"designer": "design", "test-manager": "testing", "change-manager": "user-docs",
               "researcher": "research"}
ROLE_STAGES = {"tester": "Test"}
DEFAULT_ROLES = ["app-builder"]
OVERDUE_MARK = "<!-- recurring-task-overdue -->"
# Who an overdue notice @mentions where the task list has no `notify`: the Company Director.
# The notice is posted by the Actions bot, so it notifies them (a comment Claude posts as their
# own account wouldn't).
DEFAULT_NOTIFY = ["anthoneyrimmer"]
COMMENTS_READ = 30
LATEST_COMMENTS_QUERY = ("query($owner:String!,$repo:String!,$n:Int!){repository(owner:$owner,name:$repo)"
                         "{issue(number:$n){comments(last:%d){nodes{body}}}}}" % COMMENTS_READ)
APPROVAL_QUERY = LATEST_COMMENTS_QUERY.replace("nodes{body}", "nodes{body createdAt author{login}}")
STAGE_FIELD = "Stage"
DEFAULT_PRIORITY = "Medium"  # a new issue's Priority, where PRIORITY_FIELD_ID is given (#680)
WORK_STAGE = "Build"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
QUARTER_MONTHS = (1, 4, 7, 10)
# The reopening comment ends with queue.py's mark, so the queue doesn't read it as the owner's
# feedback, and starts with DUE_AGAIN, so the queue knows a new occurrence began there
# (lvlup-labs/lvluplabs_operations#410). Both are the same as queue.py's.
CLAUDE_MARK = "<!-- lvlup-workflow: posted by Claude -->"
DUE_AGAIN = "Due again on"
# An approved release held for its release time (lvlup-labs/lvluplabs_operations#732). The rule is the
# plugin's release_time.py, which isn't in the projects: this is only the part the overdue check needs
RELEASE_TASK = "weekly-release"
CLAUDE_LOGIN = "lvluplabspty"  # the same as queue.py's
RELEASE_HANDOVER = re.compile(r"^\s*\*\*Ready for your approval\.?\**\s*Release\b", re.I)
PUBLISH_NOW = re.compile(r"(?:^|[\s,.;:&(-]+)(?:and\s+)?(?:please\s+)?publish\s+(?:it\s+)?now(?:,?\s+please)?[\s.!)]*$", re.I)
APPROVED = re.compile(r"^\s*(?:i\s+)?approved?(?:,?\s+(?:release\s+)?v[\d.]+)?\s*[.!]*\s*$", re.I)
WORKING_BRANCH = re.compile(r"Working branch:\s*`([^`]+)`")  # in CLAUDE.md, as the plugin's branch.py reads it


def marker(task_id):
    return f"<!-- recurring-task: {task_id} -->"


def description(task):
    """The task's issue's description: its `body`, with the marker that links them."""
    return f"{(task.get('body') or '').rstrip()}\n\n{marker(task['id'])}\n"


def same_text(one, other):
    """True if two descriptions differ only in line endings (\\r\\n from GitHub's editor) or outer spaces."""
    return (one or "").replace("\r\n", "\n").strip() == (other or "").replace("\r\n", "\n").strip()


def brisbane_date(stamp):
    """The Brisbane date of a GitHub timestamp, such as 2026-12-02T14:30:00Z."""
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(BRISBANE).date()


def every_weeks(task):
    """The number of weeks in an "every: 4 weeks" schedule, or None for another schedule."""
    match = re.fullmatch(r"(\d+) weeks", str(task["every"]))
    if not match:
        return None
    weeks = int(match.group(1))
    if not 2 <= weeks <= MAX_WEEKS:
        raise ValueError(f"task {task['id']}: 'every' must be 2 to {MAX_WEEKS} weeks (1 is 'weekly')")
    return weeks


def grace_days(task):
    return WEEKS_GRACE_DAYS if every_weeks(task) else GRACE_DAYS[task["every"]]


def weekday(task):
    """The task's `day` as a number, Monday 0."""
    name = str(task["day"]).lower()
    if name not in WEEKDAYS:
        raise ValueError(f"task {task['id']}: 'day' must be a weekday (monday to sunday)")
    return WEEKDAYS.index(name)


def first_due(task):
    """The first due date of a task due every few weeks: its `day`, on or after its `start`."""
    if "start" not in task:
        raise ValueError(f"task {task['id']}: '{task['every']}' needs a 'start'")
    try:
        start = datetime.date.fromisoformat(str(task["start"]))
    except ValueError:
        raise ValueError(f"task {task['id']}: 'start' must be a date (YYYY-MM-DD)") from None
    return start + datetime.timedelta(days=(weekday(task) - start.weekday()) % 7)


def is_due(task, day):
    """True if the task falls due on `day` (a datetime.date)."""
    every = task["every"]
    if every == "daily":
        return True
    if "day" not in task:
        raise ValueError(f"task {task['id']}: '{every}' needs a 'day'")
    if every == "weekly":
        return day.weekday() == weekday(task)
    weeks = every_weeks(task)
    if weeks:
        since = (day - first_due(task)).days
        return since >= 0 and since % (7 * weeks) == 0
    if every in ("monthly", "quarterly", "yearly"):
        if every == "quarterly" and day.month not in QUARTER_MONTHS:
            return False
        if every == "yearly":
            if "month" not in task:
                raise ValueError(f"task {task['id']}: 'yearly' needs a 'month'")
            if not 1 <= int(task["month"]) <= 12:
                raise ValueError(f"task {task['id']}: 'month' must be 1 to 12")
            if day.month != int(task["month"]):
                return False
        # A day past the end of the month (e.g. 31 in April) falls on its last day.
        last = calendar.monthrange(day.year, day.month)[1]
        return day.day == min(int(task["day"]), last)
    raise ValueError(f"task {task['id']}: unknown 'every' value {every!r}")


def run_gh(args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


class GitHub:
    """The issue actions the script needs, through the gh CLI."""

    def __init__(self, gh=run_gh, dry_run=False, field_id=None, priority_id=None):
        self.gh = gh
        self.dry_run = dry_run
        self.field_id = field_id  # the Stage field's id, for an issue with no Stage yet
        self.priority_id = priority_id  # the Priority field's id, for a new issue's default

    def recurring_issues(self):
        """Every recurring issue. Fails where the list may be cut off, as a task whose issue was left
        out would get a second one (lvlup-labs/lvluplabs_operations#715)."""
        issues = json.loads(self.gh(["issue", "list", "--state", "all", "--label", LABEL, "--limit", str(ISSUE_LIMIT),
                                     "--json", "number,title,state,body,labels,createdAt,closedAt"]))
        if len(issues) >= ISSUE_LIMIT:
            raise RuntimeError(f"only the newest {ISSUE_LIMIT} {LABEL} issues were read, so older ones may be left "
                               f"out. GitHub gives no more, so take the {LABEL} label off closed issues whose task "
                               "is no longer in the task list.")
        return issues

    def occurrence(self, issue, task, today):
        """(opened, notified) for the issue's current occurrence, or None if its comments can't
        be read (the task is then checked again tomorrow, rather than misread).

        opened: the day (Brisbane) it was opened for this occurrence, the date in its latest
        "Due again on" comment, else the day it was created. Where that comment may be older
        than the comments read, the task's last due date is used if it's later.
        notified: an overdue notice was posted since then, so it isn't posted again even where
        the label was taken off (handed over and back, or by hand).
        """
        try:
            out = self.gh(["api", "graphql", "-f", "query=" + LATEST_COMMENTS_QUERY,
                           "-F", "owner={owner}", "-F", "repo={repo}", "-F", f"n={issue['number']}"])
            nodes = json.loads(out)["data"]["repository"]["issue"]["comments"]["nodes"]
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            print(f"warning: couldn't read the comments on #{issue['number']}, checked tomorrow: {error}")
            return None
        opened, notified = None, False
        for node in nodes:
            body = node.get("body") or ""
            if body.startswith(DUE_AGAIN):
                try:
                    opened = datetime.date.fromisoformat(body[len(DUE_AGAIN):].strip()[:10])
                    notified = False
                except ValueError:
                    pass
            elif OVERDUE_MARK in body:
                notified = True
        if opened is None:
            created = issue.get("createdAt")
            if created:
                opened = brisbane_date(created)
            if len(nodes) >= COMMENTS_READ:
                due = last_due(task, today)
                if due and (opened is None or due > opened):
                    opened = due
        return (opened, notified) if opened else None

    def approved_on(self, issue):
        """The day (Brisbane) the owner last approved the release handed over on the issue, or None
        where it isn't approved: their latest comment since the hand-over is only "approved", with
        "publish now" allowed with it or after it."""
        out = self.gh(["api", "graphql", "-f", "query=" + APPROVAL_QUERY,
                       "-F", "owner={owner}", "-F", "repo={repo}", "-F", f"n={issue['number']}"])
        nodes = json.loads(out)["data"]["repository"]["issue"]["comments"]["nodes"]
        said = None  # the person's comments since the latest hand-over; None before one
        for node in nodes:
            body = node.get("body") or ""
            claudes = (body.rstrip().endswith(CLAUDE_MARK)
                       or ((node.get("author") or {}).get("login") or "").lower() == CLAUDE_LOGIN)
            if claudes:
                if RELEASE_HANDOVER.search(body):
                    said = []
                elif body.startswith(DUE_AGAIN):
                    said = None  # a new occurrence
                continue
            text = "\n".join(row for row in body.splitlines() if row.strip().lower() != "/build").strip()
            if said is not None and text:
                said.append((text, node["createdAt"]))
        for text, at in reversed(said or []):
            rest = PUBLISH_NOW.sub("", text).strip()
            if rest != text and not rest:
                continue  # "publish now" on its own adds to the comment before it
            return brisbane_date(at) if APPROVED.match(rest) else None
        return None

    def release_day(self, branch):
        """The weekday (Monday 0) of the project's release_time, read from its settings as pushed to the
        working branch: this run's own copy is the default branch's, which can be a release behind.
        None where there's none, or it can't be read."""
        try:
            config = json.loads(self.gh(["api", "repos/{owner}/{repo}/contents/.claude/lvlup-workflow.json"
                                         + (f"?ref={branch}" if branch else ""),
                                         "-H", "Accept: application/vnd.github.raw+json"]))
            return WEEKDAYS.index(str(config["release_time"]["day"]).strip().lower())
        except (RuntimeError, ValueError, KeyError, TypeError):
            return None

    def change(self, args, summary):
        """Make the change (only print it in a dry run). Returns gh's output, None in a dry run."""
        print(("[dry run] " if self.dry_run else "") + summary)
        if not self.dry_run:
            return self.gh(args)
        return None

    def set_stage(self, number, field_id, name, was=None):
        self.change(["api", "-X", "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/issue-field-values",
                     "-F", f"issue_field_values[][field_id]={field_id}",
                     "-f", f"issue_field_values[][value]={name}"],
                    f"set Stage on #{number} to {name}" + (f" (was {was})" if was else ""))

    def set_default_priority(self, number):
        """Give a new issue Priority Medium, so it isn't in Shark's No priority group
        (lvluplabs_operations#680). Only where PRIORITY_FIELD_ID is given. A failure is warned,
        not raised: the issue is made, and the queue reads no priority as Medium."""
        if not self.priority_id:
            return
        try:
            self.change(["api", "-X", "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/issue-field-values",
                         "-F", f"issue_field_values[][field_id]={self.priority_id}",
                         "-f", f"issue_field_values[][value]={DEFAULT_PRIORITY}"],
                        f"set Priority on #{number} to {DEFAULT_PRIORITY}")
        except RuntimeError as error:
            print(f"warning: couldn't set Priority on #{number}: {error}")

    def stage(self, number):
        """(field id, stage) for the issue's Stage, or None if it has none.

        The run's token can't list the organisation's fields, so the field's id comes from the
        issue. Repositories without issue fields (personal accounts) return 404: no Stage. Any other
        failure is raised, so a task isn't reopened at the Stage it was closed with.
        """
        try:
            out = self.gh(["api", f"repos/{{owner}}/{{repo}}/issues/{number}/issue-field-values"])
        except RuntimeError as error:
            # The error begins with the call, which holds the issue's number: look for "HTTP 404"
            if "HTTP 404" in str(error):
                return None
            raise
        for value in json.loads(out or "[]"):
            if value.get("issue_field_name") == STAGE_FIELD:
                option = value.get("single_select_option") or {}
                return value["issue_field_id"], option.get("name")
        return None

    def wait_until_listed(self, task_ids, sleep=time.sleep):
        """Wait until the issue list shows an issue for each task. True if it does in time."""
        if self.dry_run or not task_ids:
            return True
        waited = 0
        while True:
            issues = self.recurring_issues()
            missing = [task_id for task_id in task_ids if find_issue(issues, task_id) is None]
            if not missing:
                return True
            if waited >= WAIT_SECONDS:
                print(f"warning: new issue(s) for {', '.join(missing)} not listed after "
                      f"{WAIT_SECONDS} seconds; a run started straight away may duplicate them")
                return False
            sleep(WAIT_INTERVAL)
            waited += WAIT_INTERVAL

    def ensure_label(self):
        self.change(["label", "create", LABEL, "--color", "0E8A16", "--force",
                     "--description", "Opened by the recurring tasks workflow"],
                    f"ensure label '{LABEL}' exists")

    def ensure_overdue_label(self):
        """Create the overdue label if it's missing. An existing one (the overdue issues
        automation's, in some projects) is left as it is."""
        if self.dry_run:
            print(f"[dry run] ensure label '{OVERDUE_LABEL}' exists")
            return
        try:
            self.gh(["label", "create", OVERDUE_LABEL, "--color", OVERDUE_COLOUR,
                     "--description", OVERDUE_DESCRIPTION])
        except RuntimeError as error:
            if "already exists" not in str(error):
                raise


def find_issue(issues, task_id):
    for issue in issues:
        if marker(task_id) in (issue.get("body") or ""):
            return issue
    return None


def task_stage(task):
    """The Stage the task's issue opens at: its `stage`, else Build."""
    stage = task.get("stage")
    if stage is None:
        return WORK_STAGE
    if not isinstance(stage, str) or not stage.strip():
        raise ValueError(f"task {task['id']}: 'stage' must be a Stage's name, such as Question")
    return stage.strip()


def due_date(task, day):
    """The task's latest due date from CATCH_UP_DAYS days before `day` up to `day`, or None."""
    for back in range(CATCH_UP_DAYS + 1):
        earlier = day - datetime.timedelta(days=back)
        if is_due(task, earlier):
            return earlier
    return None


def handle(task, day, issues, github):
    """Take the action for one task due on `day`, or missed in the CATCH_UP_DAYS days before it.
    Returns what was done."""
    due = due_date(task, day)
    if due is None:
        return "not due"
    labels = list(task.get("labels", [])) + [LABEL]
    target = task_stage(task)
    if target != WORK_STAGE and not github.field_id:
        # Checked before any change, so the issue isn't opened at Build instead
        raise RuntimeError(f"'stage: {target}' needs the Stage field's id (STAGE_FIELD_ID)")
    issue = find_issue(issues, task["id"])
    if issue is None:
        args = ["issue", "create", "--title", task["title"], "--body", description(task)]
        for label in labels:
            args += ["--label", label]
        out = github.change(args, f"create issue for '{task['id']}'")
        found = re.search(r"/issues/(\d+)", out or "")
        if found:
            github.set_default_priority(found.group(1))
        elif github.dry_run:
            github.set_default_priority("(new)")
        if target != WORK_STAGE:
            # An empty Stage reads as Build, so only another stage is set
            if found:
                github.set_stage(found.group(1), github.field_id, target)
            elif github.dry_run:
                github.set_stage("(new)", github.field_id, target)
            else:
                raise RuntimeError(f"couldn't read the new issue's number to set its Stage: {out!r}")
        return "created"
    number = str(issue["number"])
    if issue["state"] == "OPEN":
        # A new issue whose Stage couldn't be set (a failed write, or its number unread) has none,
        # which reads as Build: set it now, so a timed run doesn't take it. A Stage set since is kept.
        if target != WORK_STAGE and github.stage(number) is None:
            github.set_stage(number, github.field_id, target)
            return "stage set"
        print(f"'{task['id']}' is still open (#{number}), left as it is")
        return "still open"
    closed = issue.get("closedAt")
    closed_on = brisbane_date(closed) if closed else None
    # Closed after the due day: it was open that day, so a run then would have left it as it
    # was (above), or it was opened late for this occurrence and closed since
    if due < day and closed_on and closed_on > due:
        return "done"
    # Closed on or before a missed due day, or today when due today: opened for this occurrence
    # already (by an earlier run today, then closed: lvluplabs_operations#607), or last for an
    # earlier one. One due today and closed before today can't have been opened for today.
    if due < day or (closed_on and closed_on >= due):
        # Read from the day before, so where the comments read hold no "Due again on", the
        # fallback is the previous due date and the occurrence is opened, not passed as done.
        found = github.occurrence(issue, task, due - datetime.timedelta(days=1))
        if found is None:
            return "unknown"  # left for the next run
        if found[0] >= due:
            return "done"
        print(f"'{task['id']}' was due on {due.isoformat()}, but #{number} wasn't reopened for it")
    # Before reopening, so a failed read changes nothing and a run again reopens it in full
    stage = github.stage(number)
    if not same_text(issue.get("body"), description(task)):
        # Also before reopening: a failed write leaves it closed, and it never opens with old text
        github.change(["issue", "edit", number, "--body", description(task)],
                      f"set the description of #{number} from the task list")
    github.change(["issue", "reopen", number], f"reopen #{number} for '{task['id']}'")
    current = {label["name"] for label in issue.get("labels", [])}
    edit = ["issue", "edit", number]
    for label in RESET_LABELS:
        # A label the task opens with stays, such as live-session on the weekly live session (#592)
        if label in current and label not in labels:
            edit += ["--remove-label", label]
    for label in labels:
        if label not in current:
            edit += ["--add-label", label]
    if len(edit) > 3:
        github.change(edit, f"reset labels on #{number}")
    if stage and stage[1] != target:
        github.set_stage(number, stage[0], target, was=stage[1])
    elif not stage and target != WORK_STAGE:
        github.set_stage(number, github.field_id, target)
    late = (f" Opened late, on {day.isoformat()}, as the recurring tasks run for {due.isoformat()} "
            "didn't start that day." if due < day else "")
    github.change(["issue", "comment", number, "--body", f"{DUE_AGAIN} {due.isoformat()}.{late}\n\n{CLAUDE_MARK}"],
                  f"comment on #{number}")
    return "reopened"


def last_due(task, before):
    """The task's latest due date on or before `before`, or None if none in LOOK_BACK_DAYS."""
    for back in range(LOOK_BACK_DAYS):
        day = before - datetime.timedelta(days=back)
        if is_due(task, day):
            return day
    return None


def role_for(labels, roles):
    """The role that owns a task's issue at Build, by queue.py's rule, or a person for a manual task."""
    if MANUAL_LABEL in labels:
        return "a person (manual task)"
    by_label = sorted(roles, key=lambda r: r != "researcher")  # as queue.py: the Researcher first
    labelled = next((r for r in by_label if r in ROLE_LABELS and ROLE_LABELS[r] in labels), None)
    if labelled:
        return labelled
    return next((r for r in roles if ROLE_STAGES.get(r, "Build") == "Build" and r not in ROLE_LABELS),
                roles[0])


def overdue_comment(task, due, latest, stage, repo, role, notify):
    who = " ".join(f"@{login}" for login in notify)
    every = f"every {task['every']}" if every_weeks(task) else task["every"]
    grace = ("it fell due again" if every == "daily"
             else f"the {grace_days(task)} day grace period for a "
                  f"{'task due ' + every if every_weeks(task) else every + ' task'} has passed")
    again = (f" It has fallen due again since, last on {latest.isoformat()}."
             if latest and latest > due else "")
    return "\n".join([
        f"{who} **Overdue recurring task:** {task['title']} (task `{task['id']}`, {every}) in {repo}, "
        f"owned by the {role} role, was due on {due.isoformat()}.{again}".lstrip(),
        "",
        f"What's missing: this issue is still open at {stage or 'a working stage'}, not closed or handed over "
        f"for review, and {grace}.",
        "",
        "It stays where it is, so a session can still do the task late. The `overdue` label comes off once "
        "it's closed or handed over.",
        "",
        OVERDUE_MARK,
        CLAUDE_MARK,
    ])


def release_waits_until(due, approved, weekday):
    """The first day an approved release could go out: the release day on or after the day it was due,
    or the day it was approved where that's later."""
    return max(due + datetime.timedelta(days=(weekday - due.weekday()) % 7), approved)


def release_waiting(task, issue, today, github, branch):
    """True for an approved release that's waiting for its release time: not overdue until a day after
    the first day it could go out has passed, as one missed that night goes out the next."""
    if task["id"] != RELEASE_TASK:
        return False
    weekday = github.release_day(branch)
    if weekday is None:
        return False
    try:
        approved = github.approved_on(issue)
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"warning: couldn't read the approval on #{issue['number']}: {error}")
        return False
    found = github.occurrence(issue, task, today) if approved else None
    return bool(found) and today <= release_waits_until(found[0], approved, weekday) + datetime.timedelta(days=1)


def check_overdue(task, today, issues, github, repo="this repository", roles=None, notify=None, paused=False,
                  branch=None):
    """Check one task was done on time. Returns what was found. Only issues that were open before
    today's run are read, so an issue this run created or reopened isn't checked. In a paused
    project, labels still come off done tasks, but no notice is given."""
    issue = find_issue(issues, task["id"])
    if issue is None:
        return "no issue"
    number = str(issue["number"])
    labels = {label["name"] for label in issue.get("labels", [])}
    labelled = OVERDUE_LABEL in labels
    if issue["state"] != "OPEN":
        if labelled:
            github.change(["issue", "edit", number, "--remove-label", OVERDUE_LABEL],
                          f"take {OVERDUE_LABEL} off #{number} (closed)")
        return "done"
    due, notified = None, False
    if not labelled:
        found = github.occurrence(issue, task, today)
        if found is None:
            return "unknown"
        due, notified = found
        if today < due + datetime.timedelta(days=grace_days(task)):
            return "on time"
    stage = github.stage(number)
    stage_name = stage[1] if stage else None
    if stage_name in HANDED_OVER or REVIEW_LABEL in labels or DESIGN_REVIEW_LABEL in labels:
        if labelled:
            github.change(["issue", "edit", number, "--remove-label", OVERDUE_LABEL],
                          f"take {OVERDUE_LABEL} off #{number} (handed over)")
        return "handed over"
    if stage_name == WAITING or WAITING_LABEL in labels:
        if labelled:
            github.change(["issue", "edit", number, "--remove-label", OVERDUE_LABEL],
                          f"take {OVERDUE_LABEL} off #{number} (waiting)")
        return "waiting"
    if release_waiting(task, issue, today, github, branch):
        if labelled:
            github.change(["issue", "edit", number, "--remove-label", OVERDUE_LABEL],
                          f"take {OVERDUE_LABEL} off #{number} (approved, waiting for its release time)")
        return "waiting for its release time"
    if labelled:
        return "still overdue"  # notified once already
    if paused:
        return "paused"
    if notified:
        # Notified for this occurrence already (the label was taken off since): label only
        github.ensure_overdue_label()
        github.change(["issue", "edit", number, "--add-label", OVERDUE_LABEL],
                      f"add {OVERDUE_LABEL} back to #{number} (notified already)")
        return "still overdue"
    people = list(notify or DEFAULT_NOTIFY)
    body = overdue_comment(task, due, last_due(task, today), stage_name, repo,
                           role_for(labels, roles or DEFAULT_ROLES), people)
    if github.dry_run:
        print("  " + body.replace("\n", "\n  "))
    # Label first, so a failed comment isn't repeated every day
    github.ensure_overdue_label()
    github.change(["issue", "edit", number, "--add-label", OVERDUE_LABEL], f"add {OVERDUE_LABEL} to #{number}")
    github.change(["issue", "comment", number, "--body", body],
                  f"comment on #{number}: '{task['id']}' overdue (due {due.isoformat()})")
    return "overdue"


def project_settings(path):
    """(roles, paused) from .claude/lvlup-workflow.json, read as queue.py reads the roles."""
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError):
        return list(DEFAULT_ROLES), None
    roles = config.get("roles")
    if isinstance(roles, str):
        roles = [roles]
    if not isinstance(roles, list):
        roles = []
    roles = [{"builder": "app-builder"}.get(r.strip().lower(), r.strip().lower())
             for r in roles if isinstance(r, str) and r.strip()]
    return roles or list(DEFAULT_ROLES), config.get("paused") or None


def working_branch(config_path):
    """The project's working branch, from CLAUDE.md or `branches` in its settings, or None for the
    default branch."""
    try:
        with open("CLAUDE.md", encoding="utf-8") as f:
            match = WORKING_BRANCH.search(f.read())
        if match:
            return match.group(1)
    except OSError:
        pass
    try:
        with open(config_path, encoding="utf-8") as f:
            return str(json.load(f)["branches"][0])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def load_notify(path):
    """The GitHub logins in the task list's `notify` (a login or a list), without @."""
    import yaml

    with open(path, encoding="utf-8") as f:
        notify = (yaml.safe_load(f) or {}).get("notify") or []
    if isinstance(notify, str):
        notify = [notify]
    return [str(login).strip().lstrip("@") for login in notify if str(login).strip()]


def load_tasks(path):
    import yaml  # only needed when reading the real list

    with open(path, encoding="utf-8") as f:
        tasks = (yaml.safe_load(f) or {}).get("tasks") or []
    ids = [task["id"] for task in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("task ids must be unique")
    return tasks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the actions without making them")
    parser.add_argument("--date", help="treat this date (YYYY-MM-DD) as today")
    parser.add_argument("--tasks", default=".github/recurring-tasks.yml")
    parser.add_argument("--config", default=CONFIG_FILE, help="the project's lvlup-workflow.json")
    parser.add_argument("--repo", help="OWNER/NAME of another repository (for a dry run against it)")
    args = parser.parse_args(argv)

    if args.repo:
        os.environ["GH_REPO"] = args.repo
    day = (datetime.date.fromisoformat(args.date) if args.date
           else datetime.datetime.now(BRISBANE).date())
    tasks = load_tasks(args.tasks)
    github = GitHub(dry_run=args.dry_run, field_id=os.environ.get("STAGE_FIELD_ID") or None,
                    priority_id=os.environ.get("PRIORITY_FIELD_ID") or None)
    print(f"{len(tasks)} recurring task(s), today is {day.isoformat()} (Brisbane)")
    if not tasks:
        return 0
    issues = github.recurring_issues()
    due = [task for task in tasks if due_date(task, day)]
    failed = False
    if due:
        github.ensure_label()
        created = []
        for task in tasks:
            try:
                if handle(task, day, issues, github) == "created":
                    created.append(task["id"])
            except RuntimeError as error:
                # Handle the other tasks, then fail the run so its failure email is sent
                print(f"error: '{task['id']}' failed: {error}")
                failed = True
        github.wait_until_listed(created)
    else:
        print("nothing due")
    roles, paused = project_settings(args.config)
    if paused:
        print(f"project paused ({paused}): its tasks are paused, not overdue")
    repo = args.repo or os.environ.get("GH_REPO") or "this repository"
    notify = load_notify(args.tasks)
    branch = working_branch(args.config)
    found = {}
    for task in tasks:
        try:
            result = check_overdue(task, day, issues, github, repo, roles, notify, paused=bool(paused),
                                   branch=branch)
        except RuntimeError as error:
            # Check the other tasks, then fail the run so its failure email is sent
            print(f"error: checking '{task['id']}' failed: {error}")
            failed, result = True, "failed"
        found.setdefault(result, []).append(task["id"])
    print("overdue check: " + "; ".join(f"{what}: {', '.join(ids)}" for what, ids in sorted(found.items())))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
