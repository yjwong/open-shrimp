package place.wong.shrimp.companion.data;

import place.wong.shrimp.companion.data.IWhatsAppWatcher;
import place.wong.shrimp.companion.data.WhatsAppBatch;
import place.wong.shrimp.companion.data.WhatsAppChats;
import place.wong.shrimp.companion.data.WhatsAppHandover;
import place.wong.shrimp.companion.data.WhatsAppMedia;

/**
 * The uid-0 side of the WhatsApp message reader. Implemented by
 * WhatsAppReaderService; every call blocks the caller for as long as the root
 * process takes, so none of these may be invoked from the main thread.
 *
 * There is no way to close the snapshot from here on purpose. The snapshot
 * belongs to the binding, not to any one caller: it is deleted when the last
 * client unbinds, and a call that deleted it out from under the others is
 * exactly what the app-side lease exists to prevent.
 */
interface IWhatsAppReader {
    /**
     * Bring the private snapshot up to date with the live message store, and
     * open it. Returns the number of bytes copied, which is 0 when the store
     * has not been written since the last call — a caller woken by log
     * activity that carried nothing new pays almost nothing to find that out.
     */
    long refresh();

    /** Highest message._id in the snapshot, the watermark a first read starts from. */
    long latestMessageId();

    /**
     * Every chat a selection may be made from, most recently active first,
     * each labelled well enough for a person to recognise. Contact names come
     * from a second, much smaller database, which this brings up to date on
     * the way past; refresh() deliberately leaves it alone, because the
     * message path is woken constantly and names are wanted only here.
     *
     * The row ids mean nothing off this device, and nothing beyond the life of
     * the store they were read from — a selection is kept as JIDs.
     */
    WhatsAppChats chats();

    /**
     * The chats query picks out, most recently active first, matched with
     * WhatsAppChat.matches before the transaction budget is spent.
     *
     * Filtering after chats() would only ever search what fitted in its
     * transaction, so a chat quiet for months, past the budget, could never
     * be found by name. Here every listed chat is tested and only the matches
     * are charged against the budget. An empty or null query matches every
     * chat and so is bounded the same way chats() is.
     *
     * No row limit is applied here. The caller removes chats its read
     * allowlist refuses and only then takes its limit, so a limit applied on
     * this side would come back short by however many refused chats it
     * counted.
     */
    WhatsAppChats findChats(String query);

    /**
     * The chat row ids the given JIDs name in the open snapshot, for
     * messagesAfter. One entry per JID given, in the same order, and -1 where
     * the store carries no such chat — so a selection that names no surviving
     * chat resolves to nothing and reads nothing.
     *
     * Positional rather than a bare set of ids because the caller holds a
     * per-chat admission floor keyed by JID, and a row id it could not put a
     * JID back to is a floor it could not apply.
     *
     * Asked of the store directly rather than worked out from chats(), which
     * costs a fifth of a second and a two-hundred-kilobyte transaction, and
     * which is bounded by that transaction — a selected chat past the bound
     * would silently stop being read.
     */
    long[] resolveChats(in String[] jids);

    /**
     * Call watcher whenever WhatsApp's write-ahead log settles after being
     * written, until unwatch() or the caller's process dies. Replaces any
     * watcher already registered.
     *
     * The watch lives here because nothing but uid 0 can see the log at all.
     * Its mask is IN_MODIFY: WhatsApp holds the log open, so close-write never
     * fires and a watch built on it would silently never trigger.
     */
    void watch(IWhatsAppWatcher watcher);

    /** Stop watching the log. */
    void unwatch();

    /**
     * Inbound messages with _id greater than cursor, oldest first, at most
     * limit of them, from the chats named by chatRowIds and no others. Fewer
     * may come back than the snapshot holds: the batch is also bounded by how
     * much text fits in one Binder transaction.
     *
     * chatFloors runs parallel to chatRowIds and gives each chat a second,
     * per-chat floor its rows must also clear. The cursor is one number across
     * every chat, so it alone cannot say when any one of them was added to the
     * selection; without the floor a chat ticked while the cursor sat still
     * would deliver its whole backlog.
     *
     * An empty selection reads nothing and retires nothing. It is never
     * "every chat" — a caller that has not loaded its selection yet has to get
     * back silence, not the user's whole history.
     */
    WhatsAppBatch messagesAfter(long cursor, in long[] chatRowIds, in long[] chatFloors, int limit);

    /**
     * The tail of one chat, oldest first, for a handover the user asked for by
     * name. Unlike messagesAfter this carries outbound rows too: a transcript
     * missing one side cannot be read.
     *
     * Selection is by JID, not row id, for the same reason a saved selection
     * is: row ids are renumbered by a backup restore. The chat need not be one
     * that is being read continuously — a handover is consent for one chat
     * once, and it neither consults the reading selection nor joins it.
     *
     * At most limit messages, and fewer when the transaction budget binds
     * first; either way what is dropped is the oldest, and the returned
     * truncated flag says older messages were left behind.
     */
    WhatsAppHandover handover(String jid, int limit);

    /**
     * handover with a timestamp floor, for a conversation read the host asked
     * for: the newest limit messages whose timestamp is above after (epoch
     * milliseconds), oldest first. after below zero means no floor, which is
     * exactly handover. truncated then says more messages exist after the
     * floor than were carried.
     *
     * Returns null when the store carries no chat under jid, where handover
     * throws: a host asking about a chat that is not there gets a distinct
     * answer from a store that could not be read.
     */
    WhatsAppHandover readChat(String jid, long after, int limit);

    /**
     * The message with a file that keyId names in the chat jid names, and the
     * file's size: an image, voice note, video, document, GIF or sticker.
     *
     * jid may be the chat's raw JID or the phone JID a LID chat resolves to,
     * which is the form message rows carry. The answer says which chat the
     * message is in, as the store has it, so the caller can put it to the
     * allowlist before reading a byte; nothing is decided here.
     *
     * Only files under WhatsApp's own media directories are considered,
     * whatever the row's path says.
     */
    WhatsAppMedia media(String jid, String keyId);

    /**
     * Up to length bytes of the file media() found for the same jid and keyId,
     * from offset. Fewer come back at the end of the file, and none past it.
     * Throws IllegalStateException when the message or its file is gone.
     */
    byte[] mediaBytes(String jid, String keyId, long offset, int length);
}
