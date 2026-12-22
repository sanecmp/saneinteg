# Schedules and limits

A schedule sets **when someone can sign in**, using the time zone set for each computer in Sanea. Limits set **how much time and how many launches** each account gets per interval.

## Limit an application

In **Activity**, find the application under the right account. Select **Limit** or **Edit limit**, choose an interval if prompted, enter the minutes and save. **Save for everyone** changes the limit for all accounts on a shared schedule.

For example, a 30-minute Firefox limit on weekdays from 16:00 to 19:00 gives Katya 30 minutes each weekday. Opening a second window does not count as another launch.

To limit launches, go to **Users → Configure**, select the interval and find **Applications**. Select **Add** if the application is missing. Set **Minutes**, **Launches** or both, then select **Save**. A blank field means no limit for that field. Zero blocks the application.

If an application starts under different names, add alternatives under **Detection rules**. Any one match is enough. These rules apply across all computers.

## Share a schedule

1. Go to **Users → Shared schedules → Create schedule**.
2. Name the schedule and set the allowed intervals.
3. Under **Assign to**, select the accounts and choose **Save**. To assign the schedule later, leave all accounts unchecked and save.

Each account has its own counters and only **one** schedule. Assigning a new schedule **replaces** the previous one.

When editing a shared schedule, select **Change for everyone** or **Create a separate copy**. A copy has independent intervals and limits, but application detection rules remain shared.

## Pause a restriction

Open **⋯** next to the days of the week:

- **Temporarily disable this interval** removes these hours from the schedule. Sign-in requires another interval that allows it.
- **Turn off limits for this interval** keeps sign-in available without session or application limits.

For just one application, select **⋯ → Pause limit** in its row. Save your changes. Use the same menu to restore the previous settings.
