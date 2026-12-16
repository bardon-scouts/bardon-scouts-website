# Scout sections

## What it's for

The Joey Scouts, Cub Scouts, Scouts and Venturer Scouts pages, and the section details shown on the home page.

## Requirements

- **`data/sections.yaml` is the single source of truth** for each section's name, slug, age range, meeting day and time, image, description, tagline, leader title and page content. Leaders edit it in the CMS under "Scout Sections".
- The section pages (`/sections/<slug>/`) and the home page's "Our Units" list both read from that file, so a change there updates both. Don't copy meeting times or age ranges into other pages.
- `content/sections/<slug>.md` (`type: sections`) holds extra content for a section page, such as the list of events that section attends. Keep those lists in step with the events each section actually attends.
- A recurring event in those lists shows its month or season beside it (for example "Group Camp, October"), copied from the "When" line on the event's page, never an exact date (#126). Events whose page gives no recurring month have none. When an event page's month changes, update every section page that lists it.
- Age ranges belong on section pages. They're only banned on event pages.
- Rover Scouts has its own page, `content/sections/rovers.md`, marked as coming soon, and isn't in `data/sections.yaml`.

## How to check

On the dev site:
- **SE-1:** Each `/sections/<slug>/` page and the home page "Our Units" list show the same meeting day, time and age range as `data/sections.yaml`.
- **SE-2:** Each month beside an event on a section page matches the "When" line on that event's page.
