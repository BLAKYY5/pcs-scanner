# PCS Scanner: privacy policy

_Last updated: 15 December 2026_

PCS Scanner is a free Windows app used by the players of the PCS Apex Legends team to record their
games, scan the recordings for coaching, and share the results with their coach. It is not sold and
has no ads.

## What the app does with your Google account

You sign in with Google only if you want to use these features, and you can sign out at any time by
removing PCS Scanner from <https://myaccount.google.com/permissions>.

- **Google Drive**: not used any more. Older versions could put scan results in a "PCS Scans" folder in
  your Drive; this version never opens Drive. You may delete that folder yourself (the app never deletes it).
- **YouTube** (`youtube.upload`): if you turn on YouTube upload, the app uploads the videos of your scrim
  blocks to the YouTube channel you pick when signing in, with a title (your player name, the team, the date)
  and a description. It cannot read, change or delete any video. Videos are **unlisted** (anyone who has the
  link can watch) or **private**, as you choose; never public. The sound is the game only, unless you pick
  "Game + comms": then your voice app (your teammates' and guests' voices) and your mic are on the video too.

## What goes to your team's hub

The hub is your team's own server, run by your coach (not by Google or anyone else). If you joined it, the app
sends it, with your hub key:

- the scan results (small text files: what happened in your games);
- your microphone track, if you said yes to "Send my mic track" (only after the voice consent below);
- the text of your own comms, if you said yes to comms transcripts (below);
- if you turn on "Scan on the team server" (off by default): a light copy of your recording (one picture per
  second and the game sound, never the voice app or your mic) so the hub can scan it; the hub deletes it after
  30 days (your coach can change this);
- which of your YouTube videos holds which game (for Watch together and the review);
- crash reports (below) and your sharing answers.

Your coach sees what you send. Your teammates on the same hub can see your scan results, and your mic track and
transcripts only if you share them. Players of another team cannot. How long the hub keeps mic tracks is set by
your coach; ask your coach to see or delete what the hub holds about you.

## What stays on your PC

Recordings, settings, sign-in tokens (encrypted for your Windows user) and logs stay in your Windows user folder
(`%LOCALAPPDATA%\PCS Scanner` and the recordings folder you choose). Recordings are deleted
automatically according to the limits you set (number of days and maximum folder size). Clips you make are
saved next to your recordings and are never uploaded by the app.

Crash reports: if you are on your team's hub, when recording, OBS or a scan fails the app sends a short report
to that hub only (error, app and Windows version, graphics card, end of the app's log, with keys, passwords,
e-mail addresses and your Windows user name removed), for your coach. Turn it off in Settings → Team hub. Nothing
goes to any other service.

## Voice

Voice (the voice app, e.g. Discord, and your microphone) is only recorded after you confirm in the app that
your team agreed to it. Recording the voice app records everyone in your call, so turn it on only once everyone
in your calls agreed. Only the tracks you choose are sent, and only to your team's hub: never to Google Drive.
The voice-app track of your game recordings is never sent to the hub and never put in a clip.

If you choose "Share mic tracks with my team" (first-run setup or Settings), your microphone track is
shared with your teammates on the team's server, and the app downloads your teammates' shared microphone
tracks of the games you played into its own folder (`%LOCALAPPDATA%\PCS Scanner\team-tracks`), deleted
with your recording. Players of another team never get them. You can turn it off at any time in Settings;
your teammates then no longer get your track. Your voice goes into a teammate's clip only if you also turn on
"Allow my voice in teammates' clips".

Comms transcripts (off until you say yes): after a session, what you say on your own mic (never anyone else's
voice) is turned into text, on your PC or on the team's server, and kept on the hub for your coach (and your
teammates if you share your mic track). Saying no later deletes your transcripts from the hub.

Watch together (review sessions): your coach's app may record his mic and his voice app during a review session
and keep it on the hub, so the players of that game can listen again. The YouTube videos shown in Watch together
are played by YouTube's own player, so YouTube sees that you watched them.

## Other services the app contacts

- GitHub (this app's releases, and OBS's) or your team's hub: to check for and download updates.
- Hugging Face: only if you say yes to transcripts on your PC, to download the speech model once.
- Google Drive: only the weapon icons file from a "Team link" you paste in Settings (a download, nothing is sent).
No personal data is sent to these services beyond what any download sends (your internet address).

## What is never done

- No data is sold, rented or given to anyone outside your team.
- No advertising, analytics or tracking.
- Data received from Google APIs is used only for the features above, in line with the
  [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
  including its Limited Use requirements.

## Contact

Questions, a copy of your data, or deletion requests: the support email shown on PCS Scanner's Google sign-in
screen, or your team's coach. Source code: <https://github.com/BLAKYY5/pcs-scanner>.
