# First setup

In this example, Katya can use the family computer on weekdays from 16:00 to 19:00, with a break between sessions.

## Connect a computer

1. Open a terminal on the computer running Sanex.
2. In Sanea, go to **Computers → Connect computer → Open registration for 30 seconds**.
3. Before the countdown ends, run the `sudo` command shown in Sanea on the Sanex computer. If the code expires, reopen registration for a new one.

After the first sync, the computer and its local accounts appear under **Computers**. Monitoring is off by default.

Select the computer’s name, then **Edit**. Set **Timezone** to the computer’s time zone and save. The default is UTC.

## Create a user and link an account

A Sanea user groups one person’s accounts across computers. Creating a user does not create a Linux login.

1. Go to **Users → Add user**.
2. Enter **Katya** under **Name**. Under **Account**, select `katya` on the family computer. Only unlinked accounts appear here.
3. Select **Save**. Check the computer name and login on Katya’s card.

## Set limits

**Before you save:** This schedule blocks sign-in on weekends. Saving it outside the allowed hours may end Katya’s current session.

1. On Katya’s card, select **Configure** next to `katya`.
2. Select **Monitoring and limits**.
3. In the first interval, select **Weekdays** and set the times to **16:00** and **19:00**.
4. Under **Sessions**, set **One session** to 60 minutes, **Sessions per interval** to 2 and **Break** to 15 minutes.
5. Check the weekly preview and select **Save**.

For usage reports without restrictions, select **Monitoring only** instead and save.

When Sanex confirms the change, Sanea shows **The computer received the settings**. Check **Activity** for usage reports.

[Limit an application or share a schedule →](020_limits.md)
