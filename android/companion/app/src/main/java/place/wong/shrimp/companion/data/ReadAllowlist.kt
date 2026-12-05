package place.wong.shrimp.companion.data

/**
 * Which WhatsApp chats the host may read on demand, decided on the phone.
 *
 * This is the boundary that holds when the host does not: a host that can
 * sign an FCM push and answer `GET /api/reads/{id}` with any spec it likes
 * still cannot read a chat this refuses, because the decision is made here
 * against the chat as the store describes it. Group-ness comes from the JID's
 * `@g.us` server and archived from `chat.archived`; nothing the host sent
 * about a chat is consulted.
 *
 * Kept apart from the feed selection (`Prefs.whatsappChats`). That set is
 * consent to stream every new message of a chat to the host as it lands; this
 * is consent for an agent to ask for a window of a chat when a turn needs one,
 * behind an approval card each time. A chat can be one without the other.
 *
 * Keys are raw chat JIDs, the ones `IWhatsAppReader.chats` lists and the host
 * hands back as `conversation_id`. Not row ids; see [WhatsAppChat].
 */
data class ReadAllowlist(
    val mode: Mode,
    /** Refused in [Mode.EVERYTHING_EXCEPT]. Kept while another mode is on. */
    val denied: Set<String>,
    /** The only chats readable in [Mode.ONLY_THESE]. Kept while another mode is on. */
    val allowed: Set<String>,
    /** Whether groups are readable in [Mode.EVERYTHING_EXCEPT]. */
    val includeGroups: Boolean,
    /** Whether archived chats are readable in [Mode.EVERYTHING_EXCEPT]. */
    val includeArchived: Boolean,
) {
    enum class Mode {
        /** Every chat, minus [denied] and the classes the two toggles exclude. */
        EVERYTHING_EXCEPT,

        /** [allowed] and nothing else. */
        ONLY_THESE,

        /** Every read and every listing is refused. */
        OFF,
    }

    /**
     * Whether the host may read the chat *jid* names.
     *
     * The two toggles apply only to [Mode.EVERYTHING_EXCEPT], where they stand
     * in for deny-list entries a person would otherwise have to tick one chat
     * at a time. In [Mode.ONLY_THESE] a chat on the list was picked by name,
     * and a toggle overruling that pick would refuse a read the person can
     * see they allowed.
     *
     * Refusing for *archived* is the only outcome that flips with it, so
     * `allows(jid, isGroup, archived = false)` being false means the chat is
     * refused whatever the store says. That lets a read be refused before the
     * store is opened at all.
     */
    fun allows(jid: String, isGroup: Boolean, archived: Boolean): Boolean = when (mode) {
        Mode.OFF -> false
        Mode.ONLY_THESE -> jid in allowed
        Mode.EVERYTHING_EXCEPT ->
            jid !in denied &&
                (includeGroups || !isGroup) &&
                (includeArchived || !archived)
    }

    fun allows(chat: WhatsAppChat): Boolean = allows(chat.jid, chat.isGroup, chat.archived)

    companion object {
        /**
         * What a phone that has never opened the allowlist screen gets.
         *
         * Everything readable is the point of reading on demand: picking
         * chats one by one ahead of time is the chore this replaces, and each
         * read still needs a tap on its own approval card. Archived chats
         * start excluded, since archiving is already a person saying they
         * have put a chat away.
         */
        val DEFAULT = ReadAllowlist(
            mode = Mode.EVERYTHING_EXCEPT,
            denied = emptySet(),
            allowed = emptySet(),
            includeGroups = true,
            includeArchived = false,
        )

        /** Whether *jid* names a group, by its server. */
        fun isGroup(jid: String): Boolean = jid.endsWith(WhatsAppChat.GROUP_SUFFIX)
    }
}
