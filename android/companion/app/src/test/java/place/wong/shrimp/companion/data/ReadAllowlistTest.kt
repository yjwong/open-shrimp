package place.wong.shrimp.companion.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ReadAllowlistTest {
    private val mum = "6591234567@s.whatsapp.net"
    private val boss = "6598765432@s.whatsapp.net"
    private val family = "120363012345678901@g.us"

    private fun chat(jid: String, archived: Boolean = false) = WhatsAppChat(
        rowId = 1,
        jid = jid,
        name = null,
        phone = null,
        lastActivity = 0,
        recentMessages = 0,
        archived = archived,
    )

    private fun allowlist(
        mode: ReadAllowlist.Mode = ReadAllowlist.Mode.EVERYTHING_EXCEPT,
        denied: Set<String> = emptySet(),
        allowed: Set<String> = emptySet(),
        includeGroups: Boolean = true,
        includeArchived: Boolean = true,
    ) = ReadAllowlist(mode, denied, allowed, includeGroups, includeArchived)

    @Test
    fun `a phone that never opened the screen reads every unarchived chat`() {
        val default = ReadAllowlist.DEFAULT
        assertEquals(ReadAllowlist.Mode.EVERYTHING_EXCEPT, default.mode)
        assertTrue(default.allows(chat(mum)))
        assertTrue(default.allows(chat(family)))
        assertFalse(default.allows(chat(mum, archived = true)))
    }

    @Test
    fun `everything except refuses exactly the denied chats`() {
        val list = allowlist(denied = setOf(boss))
        assertTrue(list.allows(chat(mum)))
        assertFalse(list.allows(chat(boss)))
    }

    @Test
    fun `groups can be refused as a class`() {
        val list = allowlist(includeGroups = false)
        assertFalse(list.allows(chat(family)))
        assertTrue(list.allows(chat(mum)))
    }

    @Test
    fun `archived chats can be refused as a class`() {
        val list = allowlist(includeArchived = false)
        assertFalse(list.allows(chat(mum, archived = true)))
        assertTrue(list.allows(chat(mum, archived = false)))
    }

    @Test
    fun `group-ness comes from the JID, so a group named like a person is still a group`() {
        // The name is anything a group member typed. The server suffix is not.
        val disguised = chat(family).copy(name = "Mum", phone = "+65 9123 4567")
        assertFalse(allowlist(includeGroups = false).allows(disguised))
    }

    @Test
    fun `only these reads the listed chats and nothing else`() {
        val list = allowlist(mode = ReadAllowlist.Mode.ONLY_THESE, allowed = setOf(mum))
        assertTrue(list.allows(chat(mum)))
        assertFalse(list.allows(chat(boss)))
    }

    @Test
    fun `only these is not overruled by the toggles`() {
        // A chat picked by name stays readable; the toggles stand in for
        // deny-list entries and have nothing to deny here.
        val list = allowlist(
            mode = ReadAllowlist.Mode.ONLY_THESE,
            allowed = setOf(family),
            includeGroups = false,
            includeArchived = false,
        )
        assertTrue(list.allows(chat(family, archived = true)))
    }

    @Test
    fun `only these ignores the deny list`() {
        val list = allowlist(mode = ReadAllowlist.Mode.ONLY_THESE, allowed = setOf(mum), denied = setOf(mum))
        assertTrue(list.allows(chat(mum)))
    }

    @Test
    fun `off refuses every chat, whatever the lists say`() {
        val list = allowlist(mode = ReadAllowlist.Mode.OFF, allowed = setOf(mum))
        assertFalse(list.allows(chat(mum)))
        assertFalse(list.allows(chat(family)))
    }

    @Test
    fun `a refusal with archived taken as false holds for an archived chat too`() {
        // The read path refuses on the JID alone before opening the store, and
        // that is only sound if archived can never turn a refusal into a pass.
        val lists = listOf(
            allowlist(denied = setOf(mum)),
            allowlist(includeGroups = false),
            allowlist(includeArchived = false),
            allowlist(mode = ReadAllowlist.Mode.ONLY_THESE, allowed = setOf(boss)),
            allowlist(mode = ReadAllowlist.Mode.OFF),
        )
        for (list in lists) {
            for (jid in listOf(mum, family)) {
                val group = ReadAllowlist.isGroup(jid)
                if (!list.allows(jid, group, archived = false)) {
                    assertFalse(list.allows(jid, group, archived = true))
                }
            }
        }
    }

    @Test
    fun `isGroup agrees with WhatsAppChat`() {
        assertEquals(chat(family).isGroup, ReadAllowlist.isGroup(family))
        assertEquals(chat(mum).isGroup, ReadAllowlist.isGroup(mum))
    }
}
