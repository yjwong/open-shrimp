---
title: Reading WhatsApp Chats
description: Let the agent read a WhatsApp chat from your phone when a turn needs it, one approval per read.
sidebar:
  order: 7.5
---

An agent in a context with reads enabled can look up a WhatsApp chat on your paired phone and read its recent messages, without you ticking that chat for the feed first:

> What did Mum say about Saturday?

The agent lists your chats to find Mum, then asks to read hers. Telegram shows a card naming the chat and its number:

```text
Read WhatsApp chat Mum (+6591234567) — last 50 messages since 30 Nov?   [Allow] [Deny]
```

Nothing leaves the phone until you tap **Allow**. The phone then wakes, reads the chat, and sends the messages back. The agent gets them as a tool result marked untrusted, the same way it reads a picked-up event.

## Requirements

- The [Android companion](https://github.com/yjwong/open-shrimp/tree/master/android/companion) paired with the bot, on a rooted phone, with push notifications working. The bot wakes the phone through Firebase Cloud Messaging, so `android_companion.fcm_service_account_file` (or `_json`) must be set.
- A `whatsapp` event source in `event_sources`. Reads go through the same source as the feed and handovers.

## Turning reads on for a context

Add `read_sources` to each context that may read chats:

```yaml
contexts:
  default:
    directory: ~/projects
    read_sources: [whatsapp]
```

Each name must be a configured event source. Without `read_sources`, the agent in that context doesn't see the read tools at all. You can also set it in the config Mini App, on the context's page.

## The two tools

`list_conversations` returns chat names, numbers and last activity, most recent first. Give it a `query` (a name, or digits of a number) and the phone matches it against every chat before applying the limit, so a chat that has been quiet for months still turns up. Listing goes through the normal approval card, so **Allow for session** works here.

`read_conversation` reads one chat: by default the last 50 messages, at most 100. It can take an `after` timestamp to read only messages after a point. It only accepts a chat that `list_conversations` returned earlier in the same topic, so every approval card names a chat and number the phone supplied, never one the agent made up or copied out of a message.

Every read asks for approval. The read card has no session option, and no approval rule or sandbox setting skips it. This guards against prompt injection: a message the agent has just read can tell it to read another chat, and that read still needs your tap. A group's card shows the group JID (`…@g.us`) next to its name, so a group renamed "Mum" can't pass for Mum's own chat.

Until you answer the card, nothing is sent to the phone. A [scheduled task](/guides/scheduled-tasks/) that tries to read a chat while you're away waits on the card until the task's own timeout ends it, and nothing is read.

## Photos, videos and files

A photo, video, voice note, GIF, sticker or document in a chat reaches the agent as a placeholder line with an id, such as `[image id=3EB0C7A1F2] the menu`, `[video id=3EB0D41A9C]` or `[document: invoice.pdf id=3EB0E2B7F0]`, with its caption. To get the file itself, the agent passes the id to `read_attachments`, at most four per call. Files in a WhatsApp feed event work the same way: `read_inbound_event` lists the event's attachment ids.

Every file arrives unchanged, byte for byte, and is saved where the agent can work with it, for instance to cut a clip out of a video with ffmpeg or to upload a photo to Google Photos. It lands in the chat's upload folder, or inside the VM for a sandboxed context, and is deleted when the turn ends, like a file you send the bot yourself. Ask for the upload in the same message as the read. For a photo, the agent also looks at a preview downscaled to 1568 pixels on its long side.

"Unchanged" means the file WhatsApp kept on your phone. WhatsApp recompresses a photo or video sent at standard quality, and strips a photo's location and camera details, before you receive it. Only media sent in HD arrives close to the sender's full quality. Files over 256 MB are not sent. The phone has three minutes from the request to send everything, so a large video on a slow mobile link can run out of time; ask for one file at a time if that happens.

`read_attachments` has no approval card of its own. It only accepts ids that an allowed read or a picked-up event already showed in the same topic, so the file belongs to a message the agent has already been given. The phone checks again before sending: the chat must pass the read allowlist below, or be one of the chats you picked for the feed.

A file WhatsApp never downloaded, or one you have since deleted from the phone, comes back as unavailable. Files only travel when the agent asks. Nothing about them is uploaded with the feed or a handover. Contacts and locations have no file and stay as placeholders.

## Choosing what the phone will share

The companion keeps its own read allowlist, separate from the chats you pick for the feed. In the companion's settings, tap **Choose what agents may read** and pick a mode:

- **Every chat except the ones you untick.** This is the default.
- **Only the chats you tick.**
- **Off: refuse every read.**

In the first mode, two toggles cover the chats an exclusion list handles badly: **Include groups** (on by default) and **Include archived chats** (off by default). In the second, a chat you tick is readable even if it is a group or archived.

The phone applies the allowlist to both tools. A refused chat never appears in a listing, and a read of one comes back as refused without any of its messages leaving the phone. The bot can't override it: even a compromised host that can send the wake-up only gets what the phone agrees to share.

While a read is in progress the phone shows a notification naming the chat. Afterwards a notification on the **Conversation reads** channel stays behind with the chat's name and how many messages were sent, as your record of what was read.

## Limits

- Text and photos only. Voice notes, videos, stickers and other media appear as placeholders such as `[voice note]`.
- A chat you handed over from the phone, but which is neither on the read allowlist nor picked for the feed, gives back text but no photos. The phone keeps no record of a handover to check against.
- No sending. The agent can read chats, not reply in them.
- The phone has 30 seconds to pick up a request and 90 seconds to answer it. A phone that is off or offline fails the read quickly.
