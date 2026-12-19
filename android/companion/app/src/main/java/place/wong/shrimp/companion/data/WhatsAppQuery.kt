package place.wong.shrimp.companion.data

import java.io.File

/**
 * The queries the store is read with, and the rules that bound them.
 *
 * All of it decides what can ever reach the host, which is why it is here
 * rather than inside the root service: a `WHERE` clause says which rows may
 * leave the phone, [nextCursor] says which ids the feed is done with, and
 * [handoverWindow] says how much of a chat one handover carries. An id a
 * cursor has moved past is never offered again — there is no back-fill — so
 * widening the query later does not reach rows it once skipped. Pure functions
 * next to the types they produce, testable off-device.
 */
object WhatsAppQuery {
    /**
     * Ceiling on one selection.
     *
     * The ids are spliced into the SQL rather than bound, so this is what
     * keeps the statement a statement. It has to sit above the number of
     * chats a phone accumulates, which runs to thousands: selecting every
     * chat has to remain expressible, even though a selection someone made by
     * hand never approaches it.
     */
    const val MAX_CHATS = 20_000

    /**
     * Message types the feed can carry, as a SQL list.
     *
     * An allowlist mirroring `ACCEPTED_TYPES` in the host's
     * `open_shrimp/events/whatsapp.py`, which owns it: the host knows how to
     * render each type, and this is the set it can draw. It fails closed —
     * type 7 is system chatter, 15 is revoked, and a dozen rare types are
     * unidentified.
     *
     * Shared by both queries below. The picker counts what a chat would
     * deliver, so a chat that would deliver nothing has to read as empty
     * there, and it can only do that if the two lists cannot drift apart.
     */
    const val ACCEPTED_TYPES = "0, 1, 2, 3, 4, 5, 9, 13, 20"

    /**
     * How many messages one handover carries.
     *
     * A hundred messages of real conversation is a few thousand tokens — one
     * comfortable turn — and the host's own ceiling sits above it, so a bound
     * changed on one side surfaces as a rejection rather than as a chat that
     * was quietly shortened.
     */
    const val HANDOVER_MESSAGES = 100

    /**
     * The floor a chat gets when none could be worked out for it.
     *
     * No id can exceed it, so the chat delivers nothing at all. Failing that
     * way round is the point: the alternative reading of "no floor" is zero,
     * which would send the chat's entire history.
     */
    const val NO_FLOOR = Long.MAX_VALUE

    /**
     * What a JID the store carries no chat for resolves to.
     *
     * A selection outlives the row ids it names — a restore renumbers them —
     * so a JID that resolves to nothing is an ordinary answer rather than an
     * error, and the caller drops it from the query it builds.
     */
    const val UNRESOLVED_CHAT = -1L

    /**
     * How far back a chat counts as recently active, in message ids.
     *
     * Ids are handed out across every chat at once, so a span of them is a
     * span of the account's whole traffic rather than of any one conversation.
     */
    const val RECENT_WINDOW = 20_000L

    /**
     * Every chat the picker may offer, most recently active first.
     *
     * Hidden chats are excluded. `chat` holds thousands of rows that are
     * roster entries rather than conversations — an address book WhatsApp has
     * seen, not a list anyone has talked to — and the flag WhatsApp keeps them
     * out of its own chat list with is the one that separates them here. The
     * invariant that makes this safe rather than merely tidy: a hidden chat
     * has never received an inbound message of an accepted type, so no message
     * that could reach the feed lives in one.
     *
     * `recent_messages` is what the chat has lately been delivering, so a chat
     * can be judged by its noise before it is picked rather than after. It is
     * bounded below by *recentFrom* because an unbounded count is not a count
     * a screen can wait for: without a floor the subquery has to walk every
     * message of every chat, which on a real store runs to seconds, while a
     * floor lets it seek straight into the index on `(chat_row_id, _id)` and
     * read only the window.
     */
    fun chats(recentFrom: Long): String = """
        SELECT c._id AS id,
               cj.raw_string AS jid,
               cpj.raw_string AS phone_jid,
               c.subject,
               COALESCE(c.sort_timestamp, 0) AS sort_timestamp,
               COALESCE(c.archived, 0) AS archived,
               (SELECT COUNT(*) FROM message m
                 WHERE m.chat_row_id = c._id
                   AND m._id > $recentFrom
                   AND m.from_me = 0
                   AND m.message_type IN ($ACCEPTED_TYPES)) AS recent_messages
        FROM chat c
        JOIN jid cj ON cj._id = c.jid_row_id
        LEFT JOIN jid_map cm ON cm.lid_row_id = c.jid_row_id
        LEFT JOIN jid cpj ON cpj._id = cm.jid_row_id
        WHERE COALESCE(c.hidden, 0) = 0
        ORDER BY sort_timestamp DESC, c._id DESC
    """.trimIndent()

    /**
     * The chat rows a selection of JIDs names, as a statement with *count*
     * placeholders to bind them to.
     *
     * JIDs are bound rather than spliced: unlike the row ids below they are
     * text off the database, and text that reaches a statement by
     * concatenation is a statement someone else can write.
     *
     * Deliberately without the hidden filter the listing carries. That filter
     * decides what a person may be offered; this answers what a person has
     * already chosen, and narrowing it here would let a chat quietly stop
     * being read because WhatsApp reclassified it.
     */
    fun resolveChats(count: Int): String {
        require(count in 1..MAX_CHATS) { "A resolution of $count chats is outside 1..$MAX_CHATS" }
        val placeholders = List(count) { "?" }.joinToString(",")
        return """
            SELECT c._id AS id, cj.raw_string AS jid
            FROM chat c
            JOIN jid cj ON cj._id = c.jid_row_id
            WHERE cj.raw_string IN ($placeholders)
        """.trimIndent()
    }

    /**
     * Contact names, out of the separate database that holds them.
     *
     * Read as its own statement rather than joined in: `wa.db` is a different
     * file, and attaching it would put the chat listing across two snapshots
     * that are refreshed on different schedules. One small table read into a
     * map keeps the join in Kotlin, where the choice between the several names
     * a contact carries is testable.
     */
    const val CONTACTS = "SELECT jid, display_name, wa_name, nickname FROM wa_contacts"

    /**
     * Inbound messages after a cursor, from the selected chats, oldest first.
     *
     * Four filters run in SQL. The chat selection is the one that makes the
     * privacy claim true — the host is told rows are "already narrowed to the
     * chats selected in the companion UI", and this clause is where that is
     * enforced, before a row is read out of the snapshot rather than after it
     * has been uploaded. Outbound rows are dropped here too, so the user's own
     * words never leave the phone. The third is [ACCEPTED_TYPES].
     *
     * The fourth is *floors*: the lowest id each chat may deliver. The cursor
     * is one number across every chat and says nothing about when any one of
     * them was ticked, so without this a chat added while the cursor sat still
     * would deliver everything between the two. A chat with no floor of its
     * own is refused outright — the ELSE is the largest id there is — because
     * a selection whose floor could not be worked out must read nothing rather
     * than everything.
     *
     * The ids are spliced because they are `long`s, which cannot carry
     * anything but digits, and because a bound list would put the selection
     * against SQLite's variable ceiling. The `IN` is what the index on
     * `(chat_row_id, _id)` is seeked with; the floor is checked on the rows
     * that seek returns.
     *
     * Bodies are `message.text_data`. The `message_text` table is link-preview
     * metadata, not message content.
     */
    fun messagesAfter(floors: Map<Long, Long>): String {
        require(floors.isNotEmpty()) { "A query needs at least one chat; an empty selection reads nothing" }
        require(floors.size <= MAX_CHATS) { "A selection of ${floors.size} chats is past the ceiling of $MAX_CHATS" }
        val chatRowIds = floors.keys
        val arms = floors.entries.joinToString(" ") { "WHEN ${it.key} THEN ${it.value}" }
        return """
            SELECT m._id AS id, m.key_id, m.from_me, m.timestamp, m.message_type, m.text_data,
                   c.subject,
                   cj.raw_string AS chat_jid, cj.server AS chat_server,
                   cpj.raw_string AS chat_phone_jid,
                   m.sender_jid_row_id,
                   sj.raw_string AS sender_jid, sj.server AS sender_server,
                   spj.raw_string AS sender_phone_jid,
                   mm.mime_type, mm.media_caption, mm.file_path
            FROM message m
            JOIN chat c ON c._id = m.chat_row_id
            JOIN jid cj ON cj._id = c.jid_row_id
            LEFT JOIN jid_map cm ON cm.lid_row_id = c.jid_row_id
            LEFT JOIN jid cpj ON cpj._id = cm.jid_row_id
            LEFT JOIN jid sj ON sj._id = m.sender_jid_row_id
            LEFT JOIN jid_map sm ON sm.lid_row_id = m.sender_jid_row_id
            LEFT JOIN jid spj ON spj._id = sm.jid_row_id
            LEFT JOIN message_media mm ON mm.message_row_id = m._id
            WHERE m._id > ?
              AND m.chat_row_id IN (${chatRowIds.joinToString(",")})
              AND m._id > (CASE m.chat_row_id $arms ELSE $NO_FLOOR END)
              AND m.from_me = 0
              AND m.message_type IN ($ACCEPTED_TYPES)
            ORDER BY m._id
            LIMIT ?
        """.trimIndent()
    }

    /**
     * The tail of one chat, newest first, for a handover.
     *
     * Two of [messagesAfter]'s three filters are gone. The cursor is absent
     * because a handover reads from the head of the chat and retires nothing —
     * a chat that is both watched and handed over keeps delivering through the
     * feed unchanged. `from_me` is absent because a handover is a conversation
     * and not a feed, and a transcript with one side removed cannot be read;
     * that is the widest this feature reaches, and it is bought with the
     * user having pointed at the chat.
     *
     * The chat is bound as one row id rather than spliced as a set, because a
     * handover is always exactly one chat — a query that could name several is
     * a query that could name all of them. [ACCEPTED_TYPES] stays: the host
     * owns what it can draw, so a type it cannot render still never leaves the
     * phone.
     *
     * Newest first with a limit, reversed in Kotlin, so the tail is an index
     * seek on `(chat_row_id, _id)` rather than a walk of the whole chat.
     *
     * *floored* adds `m.timestamp > ?`, the `after` bound of a conversation
     * read, in epoch milliseconds as the column stores them. It filters the
     * rows the seek returns rather than steering the seek, so the newest
     * `LIMIT` rows past the floor come back and the one-past-the-limit row
     * still means more exist after it. A floor newer than every message in a
     * chat walks that chat's whole index range to find nothing; the walk is
     * of one chat, never the store. The unfloored form carries no timestamp
     * test at all, because `NULL > x` is not true and a row with no timestamp
     * would silently drop out of a handover. Bind it with [recentMessagesArgs].
     */
    fun recentMessages(floored: Boolean = false): String = """
        SELECT m._id AS id, m.key_id, m.from_me, m.timestamp, m.message_type, m.text_data,
               c.subject,
               cj.raw_string AS chat_jid, cj.server AS chat_server,
               cpj.raw_string AS chat_phone_jid,
               m.sender_jid_row_id,
               sj.raw_string AS sender_jid, sj.server AS sender_server,
               spj.raw_string AS sender_phone_jid,
               mm.mime_type, mm.media_caption, mm.file_path
        FROM message m
        JOIN chat c ON c._id = m.chat_row_id
        JOIN jid cj ON cj._id = c.jid_row_id
        LEFT JOIN jid_map cm ON cm.lid_row_id = c.jid_row_id
        LEFT JOIN jid cpj ON cpj._id = cm.jid_row_id
        LEFT JOIN jid sj ON sj._id = m.sender_jid_row_id
        LEFT JOIN jid_map sm ON sm.lid_row_id = m.sender_jid_row_id
        LEFT JOIN jid spj ON spj._id = sm.jid_row_id
        LEFT JOIN message_media mm ON mm.message_row_id = m._id
        WHERE m.chat_row_id = ?
          AND m.message_type IN ($ACCEPTED_TYPES)${if (floored) "\n          AND m.timestamp > ?" else ""}
        ORDER BY m._id DESC
        LIMIT ?
    """.trimIndent()

    /**
     * The bind arguments for [recentMessages], in placeholder order.
     *
     * *after* null means no floor, and picks the statement without one; the
     * statement and its arguments are chosen together here so the two cannot
     * disagree about how many placeholders there are. *scan* is the row limit
     * as the caller wants it scanned, one past what it may keep.
     */
    fun recentMessagesArgs(chatRowId: Long, after: Long?, scan: Int): Array<String> =
        if (after == null) {
            arrayOf(chatRowId.toString(), scan.toString())
        } else {
            arrayOf(chatRowId.toString(), after.toString(), scan.toString())
        }

    /**
     * The one chat a JID names, and what a handover labels it with.
     *
     * Bound rather than spliced, as [resolveChats] is and for the same reason.
     * Deliberately without the hidden filter, likewise: that filter decides
     * what a person may be *offered*, not what they may choose, and a chat on
     * the picker is a chat that may be sent.
     */
    const val CHAT_BY_JID = """
        SELECT c._id AS id,
               cj.raw_string AS jid,
               cj.server AS server,
               cpj.raw_string AS phone_jid,
               c.subject,
               COALESCE(c.archived, 0) AS archived
        FROM chat c
        JOIN jid cj ON cj._id = c.jid_row_id
        LEFT JOIN jid_map cm ON cm.lid_row_id = c.jid_row_id
        LEFT JOIN jid cpj ON cpj._id = cm.jid_row_id
        WHERE cj.raw_string = ?
        LIMIT 1
    """

    /**
     * One message with a file, found by its key within the chat a JID names.
     *
     * The JID is matched raw or through `jid_map`, because the host names a
     * chat by what its rows carry — the phone JID a LID chat resolves to —
     * while the chat row itself may be keyed by the LID. The chat is resolved
     * first so the message is found by a seek on `chat_row_id` rather than a
     * walk of every message's key. Only the types the host draws as a file
     * answer (`ATTACHMENT_KINDS` in its `open_shrimp/events/whatsapp.py`):
     * image, voice note, video, document, GIF and sticker. An id for a
     * contact or a location reads as not found.
     *
     * Bind as `(jid, jid, keyId)`.
     */
    const val MEDIA_BY_KEY = """
        SELECT cj.raw_string AS chat_jid,
               COALESCE(c.archived, 0) AS archived,
               m.message_type,
               mm.file_path, mm.mime_type
        FROM message m
        JOIN chat c ON c._id = m.chat_row_id
        JOIN jid cj ON cj._id = c.jid_row_id
        LEFT JOIN message_media mm ON mm.message_row_id = m._id
        WHERE m.chat_row_id IN (
                SELECT c2._id FROM chat c2
                JOIN jid j2 ON j2._id = c2.jid_row_id
                LEFT JOIN jid_map m2 ON m2.lid_row_id = c2.jid_row_id
                LEFT JOIN jid p2 ON p2._id = m2.jid_row_id
                WHERE j2.raw_string = ? OR p2.raw_string = ?)
          AND m.key_id = ?
          AND m.message_type IN (1, 2, 3, 9, 13, 20)
        LIMIT 1
    """

    /**
     * Where WhatsApp keeps media, as uid 0 sees shared storage.
     *
     * `/data/media/0` is what `/storage/emulated/0` is mounted from, and it is
     * there in the global mount namespace the root shell runs in, where the
     * per-app `/storage` views are not. The first is the scoped-storage home
     * WhatsApp moved to; the second is where older installs still keep it.
     */
    private val MEDIA_ROOTS = listOf(
        "/data/media/0/Android/media/com.whatsapp/WhatsApp",
        "/data/media/0/WhatsApp",
    )

    /** Spellings of shared storage an absolute `file_path` may start with. */
    private val SHARED_STORAGE_PREFIXES = listOf(
        "/storage/emulated/0/",
        "/storage/self/primary/",
        "/sdcard/",
    )

    /** [MEDIA_ROOTS] with symlinks resolved, once: the roots never move. */
    private val canonicalRoots by lazy { MEDIA_ROOTS.map { File(it).canonicalPath + File.separator } }

    /**
     * The files a `message_media.file_path` may name, in the order to try
     * them; empty when it names none this reader may open.
     *
     * Current WhatsApp stores the path relative to its media directory
     * (`Media/WhatsApp Images/IMG-….jpg`); older rows carry an absolute
     * shared-storage path. Either way a candidate has to land inside
     * [MEDIA_ROOTS] once `..` and symlinks are resolved. The reader runs as
     * uid 0, so a path that escaped them would be a read of anything on the
     * device; the path is WhatsApp's, but it is still text out of a database.
     */
    fun mediaCandidates(filePath: String?): List<File> {
        val path = filePath?.trim()?.takeIf { it.isNotEmpty() } ?: return emptyList()
        val candidates = if (path.startsWith("/")) {
            val shared = SHARED_STORAGE_PREFIXES.firstOrNull { path.startsWith(it) }
            listOf(if (shared != null) "/data/media/0/" + path.removePrefix(shared) else path)
        } else {
            MEDIA_ROOTS.map { "$it/$path" }
        }
        return candidates.map(::File).filter { file ->
            val canonical = file.canonicalPath
            canonicalRoots.any(canonical::startsWith)
        }
    }

    /** The first of [mediaCandidates] that is on the phone, or null. */
    fun mediaFile(filePath: String?): File? = mediaCandidates(filePath).firstOrNull { it.isFile }

    /**
     * The id the caller may advance its cursor to after a batch.
     *
     * The batch itself is not the answer. Most of what the query walks past is
     * filtered out — an unselected chat, an outbound row, a type the host
     * cannot draw — and those ids are examined and finished with even though
     * no row carries them. When the scan reached the end of the snapshot
     * (*exhausted*: stopped for want of rows, not because the row limit or the
     * transaction budget cut it short), every id up to [latestId] has been
     * examined, so the cursor goes there. Without that the cursor would trail
     * the skipped rows forever and every query would re-walk them.
     *
     * The cursor only ever moves forward. A caller holding a cursor past the
     * snapshot's own watermark keeps it.
     */
    fun nextCursor(cursor: Long, lastRowId: Long?, exhausted: Boolean, latestId: Long): Long =
        when {
            exhausted -> maxOf(cursor, latestId)
            lastRowId != null -> lastRowId
            // Not exhausted and nothing read is not reachable: a batch stops
            // early only after appending a row. Standing still is the answer
            // that cannot retire an id that was never looked at.
            else -> cursor
        }

    /**
     * The cursor to keep once the host has answered an uploaded batch.
     *
     * *acknowledged* is the highest id the host says it is done with, and it
     * is the only thing that may move the cursor past a row that left the
     * phone: the host's own dedup does not survive a restart, so the phone's
     * watermark is the durable one and it may not run ahead of what was
     * accepted.
     *
     * When the whole batch drained, the phone may go further than the host
     * did — on to *batchCursor*, which counts the ids the query walked past
     * and filtered out. Those never reached the host and never will, so
     * waiting for it to acknowledge them would leave the cursor trailing them
     * forever.
     *
     * Anything less means the host stopped part-way, so the cursor stops
     * exactly there and the rest of the batch is offered again. A null answer
     * retires nothing.
     */
    fun acknowledgedCursor(
        cursor: Long,
        batchCursor: Long,
        lastUploaded: Long,
        acknowledged: Long?,
    ): Long = when {
        acknowledged == null -> cursor
        acknowledged >= lastUploaded -> maxOf(cursor, batchCursor)
        else -> maxOf(cursor, acknowledged)
    }
}
