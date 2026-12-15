# PCS Scanner: privacy policy

_Last updated: 15 December 2026_

PCS Scanner is a free Windows app used by the players of the PCS Apex Legends team to record their
games, scan the recordings for coaching, and share the results with their coach. It is not sold and
has no ads. Nobody on the team is under 18.

## What the app does with your Google account

You sign in with Google only if you want to use these features, and you can sign out at any time by
removing PCS Scanner from <https://myaccount.google.com/permissions>.

- **Google Drive**: not used any more. Older versions could put scan results in a "PCS Scans" folder in
  your Drive; this version never opens Drive. You may delete that folder yourself (the app never deletes it).
- **YouTube** (`youtube.upload`): if you turn on YouTube upload, the app uploads the videos of your scrim
  blocks to the YouTube channel you pick when signing in, with a title (your player name, the team, the date)
  and a description. It cannot read, change or delete any video. Videos are **unlisted** (anyone who has the
  link can watch) or **private**, as you choose in Settings; a video is public only if you pick "Public" for it
  in the YouTube list. The sound is the game only, unless you pick "Game + comms": then the voice call
  (Discord / TeamSpeak) goes in only when you and every player of those games said yes to the call being
  recorded, as the team hub knows it; otherwise the video gets the game and your own mic only. Guests in the call
  the hub doesn't know about must agree too.

## What goes to your team's hub

The hub is your team's own server, run by your coach (not by Google or anyone else). If you joined it, the app
sends it, with your hub key:

- the scan results (small text files: what happened in your games);
- your microphone track, if you said yes to sharing your mic (below);
- the text of your own comms, if you said yes to comms transcripts (below);
- if you turn on "Scan on the team server" (off by default): a light copy of your recording (one picture per
  second and the game sound, never the voice call or your mic) and, when the scan needs them, short clips of the
  picture only (60 frames a second, no sound) so the hub can scan it; the hub deletes them after 30 days (your
  coach can change this);
- which of your YouTube videos holds which game (for Watch together and the review);
- crash reports (below) and your answers to the questions about your mic, the voice call, clips and transcripts.

Who sees it: your coach sees what you send. Players of your own roster can see your scan results and your
YouTube links, and your mic track and transcripts only if you share them. Players of the other roster or another
team see none of it, unless your coach gives one of them access to your roster by hand (never to your voice).

How long: your mic tracks and transcripts are deleted from the hub 90 days after they were sent. If you turn off
"My team agreed that our voice comms are recorded" or "Send my mic track to the team" in Settings, or you leave the
team (your key is removed), the hub deletes your mic tracks and transcripts at once, and teammates' apps delete their
copies within a day. Answering "No" to "Share my mic with my team" only stops sharing: your teammates no longer get
your mic tracks (their copies are deleted within a day), but the hub keeps them for your coach.

Your data: Settings → "Download my data" (at the very bottom) gives you a zip of everything the hub holds about
you. Ask your coach to delete anything else.

Backups: the hub makes a backup every night (its database, with your answers, transcripts, crash reports and the
addresses your app connected from, and the scan files; mic tracks and review talk only if your coach turns that
on). Copies are kept on the hub PC and on the coach's PC, and an encrypted copy (only the coach holds the key) goes
to the coach's Google Drive. Something deleted leaves the backups within 14 days.

Discord: if your coach turns it on, the hub posts short messages in the team's Discord (a block report is ready:
placement and a link; new coach notes for a player: the player's name). Never voice, transcripts or files.

Share links: the coach can send a read-only link to one scrim block report that opens without a key (at most 90
days). It shows "Player 1", "Player 2"… and no video links, unless the coach ticks names or videos for that link.

## What stays on your PC

Recordings, settings, sign-in tokens (encrypted for your Windows user) and logs stay in your Windows user folder
(`%LOCALAPPDATA%\PCS Scanner` and the recordings folder you choose). Recordings are deleted
automatically according to the limits you set (number of days and maximum folder size). Clips you make are
saved next to your recordings and are never uploaded by the app.

Crash reports: if you are on your team's hub, when recording, OBS or a scan fails the app sends a short report
to that hub only (error, app and Windows version, graphics card, end of the app's log, with keys, passwords,
e-mail addresses, your Windows user name, addresses and device names removed), for your coach. Turn it off in
Settings → Team hub. Nothing goes to any other service.

## Voice

Voice is only recorded after you said yes in the app, and only sent to your team's hub: never to Google Drive.
Two separate questions, each with its own switch in Settings:

- **Share my mic with my team**: your microphone is recorded on its own track, sent to the team hub and shared
  with your roster. "No" stops the sharing (the hub keeps your tracks for your coach); to have them deleted, turn
  off "Send my mic track to the team" or the team-agreement switch (see "How long" above).
- **Record the voice call** (Discord / TeamSpeak): records everyone in your call, so say yes only once everyone in
  your calls agreed (in Switzerland and many other countries, recording a private conversation needs everyone's
  consent). The voice-call track of your game recordings stays on your PC: it is never sent to the hub, never put
  in a clip, and goes on YouTube only as described above.

If you share your mic, the app downloads your teammates' shared mic tracks of the games you played into its own
folder (`%LOCALAPPDATA%\PCS Scanner\team-tracks`), deleted with your recording or when a teammate stops sharing.
Your voice goes into a teammate's clip only if you also turn on "Allow my voice in teammates' clips".

Comms transcripts (off until you say yes): after a session, what you say on your own mic (never anyone else's
voice) is turned into text, on your PC or on the team's server, and kept on the hub for your coach (and your
roster if you share your mic). Saying no later deletes your transcripts from the hub, half-made ones included.

Watch together (review sessions): your coach's app records his mic and his voice call during a review session
only while every player who joined the session said yes to the call being recorded; it pauses as soon as someone
who didn't joins. The players of that game can listen to it again. People in the call who are not in the session
are not checked. The YouTube videos shown in Watch together are played by YouTube's own player, so YouTube sees
that you watched them.

## Other services the app contacts

- GitHub (this app's releases, and OBS's) or your team's hub: to check for and download updates.
- Hugging Face: only if you say yes to transcripts made on your PC, to download the speech model once.
- Google Drive: only the weapon icons file from a "Team link" you paste in Settings (a download, nothing is sent).
No personal data is sent to these services beyond what any download sends (your internet address).

## What is never done

- No data is sold, rented or given to anyone outside your team.
- No advertising, analytics or tracking.
- Data received from Google APIs is used only for the features above, in line with the
  [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
  including its Limited Use requirements.

## Contact

Questions or deletion requests: the support email shown on PCS Scanner's Google sign-in screen, or your
team's coach. A copy of your data: Settings → "Download my data". Source code:
<https://github.com/BLAKYY5/pcs-scanner>.
