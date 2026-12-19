package place.wong.shrimp.companion.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WhatsAppQueryTest {
    @Test
    fun `selected chats are the only ones the query can read`() {
        val sql = WhatsAppQuery.messagesAfter(mapOf(7L to 0L, 12L to 0L, 4L to 0L))
        assertTrue(sql.contains("m.chat_row_id IN (7,12,4)"))
    }

    @Test(expected = IllegalArgumentException::class)
    fun `an empty selection is refused rather than read as every chat`() {
        WhatsAppQuery.messagesAfter(emptyMap())
    }

    @Test(expected = IllegalArgumentException::class)
    fun `a selection past the ceiling is refused`() {
        WhatsAppQuery.messagesAfter((0..WhatsAppQuery.MAX_CHATS).associate { it.toLong() to 0L })
    }

    @Test
    fun `the query keeps its own filters alongside the selection`() {
        val sql = WhatsAppQuery.messagesAfter(mapOf(1L to 0L))
        assertTrue(sql.contains("m.from_me = 0"))
        assertTrue(sql.contains("m.message_type IN (0, 1, 2, 3, 4, 5, 9, 13, 20)"))
    }

    @Test
    fun `each chat only delivers above its own floor`() {
        // The cursor is one number across every chat, so it cannot say when a
        // particular chat joined the selection. Without the per-chat floor, a
        // chat ticked while the cursor sat still delivers its whole backlog.
        val sql = WhatsAppQuery.messagesAfter(mapOf(7L to 900L, 12L to 40L))
        assertTrue(sql.contains("m._id > (CASE m.chat_row_id WHEN 7 THEN 900 WHEN 12 THEN 40 ELSE"))
    }

    @Test
    fun `a chat with no floor of its own reads nothing rather than everything`() {
        // The ELSE is unreachable while the IN list and the CASE arms come
        // from one map, and it fails closed for the day they do not.
        val sql = WhatsAppQuery.messagesAfter(mapOf(1L to 0L))
        assertTrue(sql.contains("ELSE ${Long.MAX_VALUE} END"))
        assertEquals(Long.MAX_VALUE, WhatsAppQuery.NO_FLOOR)
    }

    @Test
    fun `a handover carries both sides of the conversation`() {
        // The one filter the feed has that a handover must not: a transcript
        // with the user's own words removed cannot be read.
        val sql = WhatsAppQuery.recentMessages()
        assertTrue(!sql.contains("from_me = 0"))
        assertTrue(sql.contains("m.from_me"))
    }

    @Test
    fun `a handover draws only what the host can render`() {
        assertTrue(
            WhatsAppQuery.recentMessages()
                .contains("m.message_type IN (${WhatsAppQuery.ACCEPTED_TYPES})"),
        )
    }

    @Test
    fun `a handover names exactly one chat, bound rather than spliced`() {
        // A query that could name several chats is a query that could name all
        // of them, and the JID it came from is text off the database.
        val sql = WhatsAppQuery.recentMessages()
        assertTrue(sql.contains("m.chat_row_id = ?"))
        assertTrue(!sql.contains("chat_row_id IN"))
    }

    @Test
    fun `a handover reads the tail rather than walking the chat`() {
        val sql = WhatsAppQuery.recentMessages()
        assertTrue(sql.contains("ORDER BY m._id DESC"))
        assertTrue(sql.contains("LIMIT ?"))
    }

    @Test
    fun `a handover does not consult the feed's cursor`() {
        // It reads from the head of the chat and retires nothing, so a chat
        // that is both watched and sent keeps delivering unchanged.
        assertTrue(!WhatsAppQuery.recentMessages().contains("m._id >"))
    }

    @Test
    fun `an unfloored handover carries no timestamp test`() {
        // NULL > x is not true, so a timestamp test with nothing to bind would
        // drop every row whose timestamp is missing.
        assertTrue(!WhatsAppQuery.recentMessages().contains("timestamp >"))
        assertEquals(WhatsAppQuery.recentMessages(), WhatsAppQuery.recentMessages(floored = false))
    }

    @Test
    fun `a floored read bounds by timestamp, not by message id`() {
        // after is a time the host was given; ids are not times.
        val sql = WhatsAppQuery.recentMessages(floored = true)
        assertTrue(sql.contains("AND m.timestamp > ?"))
        assertTrue(!sql.contains("m._id >"))
    }

    @Test
    fun `a floored read still takes the newest rows past the floor`() {
        // The floor filters what the tail seek returns; the order and the
        // limit are unchanged, so the newest limit messages after it come
        // back and the extra scanned row means more exist after the floor.
        val sql = WhatsAppQuery.recentMessages(floored = true)
        assertTrue(sql.contains("ORDER BY m._id DESC"))
        assertTrue(sql.indexOf("m.timestamp > ?") < sql.indexOf("ORDER BY"))
        assertTrue(sql.trimEnd().endsWith("LIMIT ?"))
    }

    @Test
    fun `a floored read keeps the handover's other filters`() {
        val sql = WhatsAppQuery.recentMessages(floored = true)
        assertTrue(sql.contains("m.chat_row_id = ?"))
        assertTrue(sql.contains("m.message_type IN (${WhatsAppQuery.ACCEPTED_TYPES})"))
        assertTrue(!sql.contains("from_me = 0"))
    }

    @Test
    fun `arguments match the statement they are bound to, in placeholder order`() {
        val plain = WhatsAppQuery.recentMessagesArgs(chatRowId = 7, after = null, scan = 101)
        assertEquals(WhatsAppQuery.recentMessages(floored = false).count { it == '?' }, plain.size)
        assertEquals(listOf("7", "101"), plain.toList())

        val floored = WhatsAppQuery.recentMessagesArgs(chatRowId = 7, after = 1_764_432_000_000, scan = 51)
        assertEquals(WhatsAppQuery.recentMessages(floored = true).count { it == '?' }, floored.size)
        assertEquals(listOf("7", "1764432000000", "51"), floored.toList())
    }

    @Test
    fun `under a floor, the row past the limit says more exist after it`() {
        // The scan is limit + 1 rows, all past the floor; HandoverWindow turns
        // the surplus into truncated without counting the chat.
        val window = HandoverWindow.of(List(51) { 10 }, limit = 50)
        assertEquals(50, window.kept)
        assertTrue(window.truncated)
        // Fewer rows after the floor than the limit is the whole span, not a window.
        val whole = HandoverWindow.of(List(12) { 10 }, limit = 50)
        assertEquals(12, whole.kept)
        assertTrue(!whole.truncated)
    }

    @Test
    fun `the listing and the chat lookup both carry archived, with null read as no`() {
        assertTrue(WhatsAppQuery.chats(recentFrom = 0).contains("COALESCE(c.archived, 0) AS archived"))
        assertTrue(WhatsAppQuery.CHAT_BY_JID.contains("COALESCE(c.archived, 0) AS archived"))
    }

    @Test
    fun `archived does not narrow the listing`() {
        // It is reported so the allowlist can decide; the SQL keeps offering
        // archived chats so the allowlist screen can show them.
        assertTrue(!WhatsAppQuery.chats(recentFrom = 0).contains("archived = 0"))
    }

    @Test
    fun `a chat is looked up by bound JID, without the picker's hidden filter`() {
        // hidden decides what may be offered, not what may be chosen.
        assertTrue(WhatsAppQuery.CHAT_BY_JID.contains("cj.raw_string = ?"))
        assertTrue(!WhatsAppQuery.CHAT_BY_JID.contains("hidden"))
    }

    @Test
    fun `the chat listing offers only chats WhatsApp itself lists`() {
        val sql = WhatsAppQuery.chats(recentFrom = 0)
        assertTrue(sql.contains("COALESCE(c.hidden, 0) = 0"))
        assertTrue(sql.contains("ORDER BY sort_timestamp DESC"))
    }

    @Test
    fun `the listing counts the same messages the tail query would deliver`() {
        val counted = WhatsAppQuery.chats(recentFrom = 856_332)
            .substringAfter("SELECT COUNT(*) FROM message m")
            .substringBefore(") AS recent_messages")
        assertTrue(counted.contains("m.from_me = 0"))
        assertTrue(counted.contains("m.message_type IN (${WhatsAppQuery.ACCEPTED_TYPES})"))
        assertTrue(WhatsAppQuery.messagesAfter(mapOf(1L to 0L)).contains("m.from_me = 0"))
    }

    @Test
    fun `the recent count is bounded, because an unbounded one walks every message`() {
        // The floor is what lets the count seek into the index on
        // (chat_row_id, _id) instead of scanning a chat's whole history.
        assertTrue(WhatsAppQuery.chats(recentFrom = 856_332).contains("m._id > 856332"))
    }

    @Test
    fun `a batch cut short by its limit retires only the rows it carried`() {
        assertEquals(880, WhatsAppQuery.nextCursor(cursor = 800, lastRowId = 880, exhausted = false, latestId = 999))
    }

    @Test
    fun `a scan that reached the end retires the ids it walked past`() {
        // The last row read is far behind the snapshot's watermark because
        // everything after it was filtered out. Those ids are finished with.
        assertEquals(999, WhatsAppQuery.nextCursor(cursor = 800, lastRowId = 880, exhausted = true, latestId = 999))
    }

    @Test
    fun `a scan that found nothing still retires what it walked past`() {
        assertEquals(999, WhatsAppQuery.nextCursor(cursor = 800, lastRowId = null, exhausted = true, latestId = 999))
    }

    @Test
    fun `a cursor past the snapshot's watermark is not dragged back`() {
        assertEquals(1200, WhatsAppQuery.nextCursor(cursor = 1200, lastRowId = null, exhausted = true, latestId = 999))
    }

    @Test
    fun `nothing read and nothing exhausted stands still`() {
        assertEquals(800, WhatsAppQuery.nextCursor(cursor = 800, lastRowId = null, exhausted = false, latestId = 999))
    }

    @Test
    fun `chats are resolved by bound JID, not by spliced text`() {
        val sql = WhatsAppQuery.resolveChats(3)
        assertTrue(sql.contains("cj.raw_string IN (?,?,?)"))
    }

    @Test
    fun `resolution does not narrow a selection by what the picker would offer`() {
        // The hidden filter decides what may be offered. Applying it here
        // would let a chat someone already chose stop being read because
        // WhatsApp reclassified it, with nothing saying so.
        assertTrue(!WhatsAppQuery.resolveChats(1).contains("hidden"))
    }

    @Test(expected = IllegalArgumentException::class)
    fun `resolving no chats at all is refused rather than read as every chat`() {
        WhatsAppQuery.resolveChats(0)
    }

    @Test(expected = IllegalArgumentException::class)
    fun `resolving past the ceiling is refused`() {
        WhatsAppQuery.resolveChats(WhatsAppQuery.MAX_CHATS + 1)
    }

    @Test
    fun `a fully accepted batch retires the rows the query filtered out too`() {
        // The host answers with the last row it was sent; the ids between that
        // and the batch cursor were dropped on the phone and never offered.
        assertEquals(
            999,
            WhatsAppQuery.acknowledgedCursor(
                cursor = 800,
                batchCursor = 999,
                lastUploaded = 880,
                acknowledged = 880,
            ),
        )
    }

    @Test
    fun `a batch the host gave up part-way through stops exactly there`() {
        assertEquals(
            850,
            WhatsAppQuery.acknowledgedCursor(
                cursor = 800,
                batchCursor = 999,
                lastUploaded = 880,
                acknowledged = 850,
            ),
        )
    }

    @Test
    fun `a batch the host accepted nothing of retires nothing`() {
        assertEquals(
            800,
            WhatsAppQuery.acknowledgedCursor(
                cursor = 800,
                batchCursor = 999,
                lastUploaded = 880,
                acknowledged = null,
            ),
        )
    }

    @Test
    fun `an answer behind the cursor cannot drag it back`() {
        assertEquals(
            800,
            WhatsAppQuery.acknowledgedCursor(
                cursor = 800,
                batchCursor = 999,
                lastUploaded = 880,
                acknowledged = 700,
            ),
        )
    }

    @Test
    fun `a relative media path lands under the scoped-storage media root`() {
        assertEquals(
            "/data/media/0/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/IMG-1.jpg",
            WhatsAppQuery.mediaCandidates("Media/WhatsApp Images/IMG-1.jpg").first().path,
        )
    }

    @Test
    fun `an absolute shared-storage path is read from what it is mounted from`() {
        assertEquals(
            "/data/media/0/WhatsApp/Media/WhatsApp Images/IMG-2.jpg",
            WhatsAppQuery.mediaCandidates("/storage/emulated/0/WhatsApp/Media/WhatsApp Images/IMG-2.jpg").single().path,
        )
    }

    @Test
    fun `a path that climbs out of the media roots names no file`() {
        assertTrue(WhatsAppQuery.mediaCandidates("../../../../data/com.whatsapp/databases/msgstore.db").isEmpty())
        assertTrue(WhatsAppQuery.mediaCandidates("/data/data/com.whatsapp/databases/msgstore.db").isEmpty())
        assertTrue(WhatsAppQuery.mediaCandidates("/storage/emulated/0/Download/secret.jpg").isEmpty())
        assertTrue(WhatsAppQuery.mediaCandidates(null).isEmpty())
        assertTrue(WhatsAppQuery.mediaCandidates("  ").isEmpty())
    }

    @Test
    fun `the media lookup reads only rows that carry a file`() {
        assertTrue(WhatsAppQuery.MEDIA_BY_KEY.contains("m.message_type IN (1, 2, 3, 9, 13, 20)"))
        assertTrue(WhatsAppQuery.MEDIA_BY_KEY.contains("m.key_id = ?"))
    }
}
