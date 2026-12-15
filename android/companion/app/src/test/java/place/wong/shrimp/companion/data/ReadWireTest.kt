package place.wong.shrimp.companion.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ReadWireTest {
    @Test
    fun `a read spec carries its floor in milliseconds`() {
        val spec = ReadSpec.parse(
            """{"request_id":"r1","source":"whatsapp","op":"read","query":null,
               "conversation_id":"6591234567@s.whatsapp.net","after":1764432000000,"limit":50}""",
        )
        assertEquals("read", spec.op)
        assertEquals("6591234567@s.whatsapp.net", spec.conversationId)
        assertEquals(1_764_432_000_000L, spec.after)
        assertEquals(50, spec.limit)
        assertNull(spec.query)
    }

    @Test
    fun `explicit nulls stay null rather than becoming a 1970 floor or the word null`() {
        val spec = ReadSpec.parse(
            """{"request_id":"r2","source":"whatsapp","op":"list","query":null,
               "conversation_id":null,"after":null,"limit":20}""",
        )
        assertNull(spec.after)
        assertNull(spec.query)
        assertNull(spec.conversationId)
    }

    @Test
    fun `a list body carries every field on every row`() {
        val chat = WhatsAppChat(
            rowId = 3,
            jid = "120363012345678901@g.us",
            name = null,
            phone = null,
            lastActivity = 1_764_432_000_000,
            recentMessages = 4,
            archived = true,
        )
        val body = JSONObject(ServerApi.readListBody(listOf(chat), omitted = 7))
        assertEquals(7, body.getInt("omitted"))
        val row = body.getJSONArray("chats").getJSONObject(0)
        assertEquals("120363012345678901@g.us", row.getString("jid"))
        assertTrue(row.has("name") && row.isNull("name"))
        assertTrue(row.has("phone") && row.isNull("phone"))
        assertEquals(1_764_432_000_000L, row.getLong("last_activity"))
        assertTrue(row.getBoolean("archived"))
        // The row id means nothing off the phone and is not sent.
        assertFalse(row.has("row_id") || row.has("rowId"))
    }

    @Test
    fun `a read body is the handover shape with archived on the chat`() {
        val handover = WhatsAppHandover(
            jid = "6591234567@s.whatsapp.net",
            name = "Mum",
            subject = null,
            archived = false,
            messages = emptyList(),
            truncated = true,
        )
        val body = JSONObject(ServerApi.readChatBody(handover))
        val chat = body.getJSONObject("chat")
        assertEquals("6591234567@s.whatsapp.net", chat.getString("jid"))
        assertEquals("Mum", chat.getString("name"))
        assertFalse(chat.getBoolean("archived"))
        assertTrue(body.getBoolean("truncated"))
        assertEquals(0, body.getJSONArray("messages").length())
    }

    @Test
    fun `an error body names the code and only carries detail when there is one`() {
        assertEquals("""{"error":"not_allowed"}""", ServerApi.readErrorBody(ReadSpec.NOT_ALLOWED))
        val failed = JSONObject(ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "no root"))
        assertEquals("unavailable", failed.getString("error"))
        assertEquals("no root", failed.getString("detail"))
    }

    @Test
    fun `an images spec carries the message ids`() {
        val spec = ReadSpec.parse(
            """{"request_id":"r3","source":"whatsapp","op":"images","query":null,
               "conversation_id":"6591234567@s.whatsapp.net","after":null,"limit":2,
               "message_ids":["3EB0AA","3EB0BB"]}""",
        )
        assertEquals(ReadSpec.OP_IMAGES, spec.op)
        assertEquals(listOf("3EB0AA", "3EB0BB"), spec.messageIds)
    }

    @Test
    fun `a spec without message ids has none`() {
        val spec = ReadSpec.parse(
            """{"request_id":"r4","source":"whatsapp","op":"list","query":null,
               "conversation_id":null,"after":null,"limit":20}""",
        )
        assertTrue(spec.messageIds.isEmpty())
    }

    @Test
    fun `an images body answers each id once, as base64 or with a reason`() {
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0xFF.toByte(), 0x00)
        val body = JSONObject(
            ServerApi.readImagesBody(
                mapOf("3EB0AA" to jpeg),
                mapOf("3EB0BB" to ReadSpec.IMAGE_NOT_DOWNLOADED),
            ),
        )
        val image = body.getJSONArray("images").getJSONObject(0)
        assertEquals("3EB0AA", image.getString("id"))
        assertEquals("image/jpeg", image.getString("mime_type"))
        assertEquals("/9j/AA==", image.getString("data"))
        val missing = body.getJSONArray("missing").getJSONObject(0)
        assertEquals("3EB0BB", missing.getString("id"))
        assertEquals("not_downloaded", missing.getString("reason"))
    }
}
