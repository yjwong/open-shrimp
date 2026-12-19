package place.wong.shrimp.companion.data

import android.os.Parcelable
import kotlinx.parcelize.Parcelize

/**
 * One message with a file, as the root reader found it, before any of the
 * file is read.
 *
 * The bytes come separately, through `IWhatsAppReader.mediaBytes`, in pieces
 * that fit the ~1 MB Binder transaction buffer, and only once the caller has
 * put [chatJid] to the allowlist. A descriptor to the file would avoid the
 * pieces, but it would carry the label of `/data/media`, which the app's own
 * SELinux domain is not granted to read.
 *
 * [chatJid] and [archived] describe the chat the message was found in, as the
 * store has them, because they are what the allowlist decides on. The JID the
 * host named the chat by is only how the row was looked up: it is the resolved
 * phone JID for a LID chat, while selections and the allowlist are keyed by
 * the raw one.
 */
@Parcelize
data class WhatsAppMedia(
    val state: Int,
    /** The raw JID of the chat holding the message; null when [state] is [NOT_FOUND]. */
    val chatJid: String?,
    val archived: Boolean,
    /** `message.message_type`: 1 for an image, 3 for a video, and so on; 0 when [state] is [NOT_FOUND]. */
    val messageType: Int,
    /** The file's length in bytes when [state] is [FOUND], else 0. */
    val size: Long,
    /** `message_media.mime_type`, what the file is uploaded as; null when unknown. */
    val mimeType: String?,
    /** The file's own name, such as `VID-20261201-WA0004.mp4`; null when there is no file. */
    val fileName: String?,
) : Parcelable {
    companion object {
        const val FOUND = 0

        /** No message with a file under that key in that chat. */
        const val NOT_FOUND = 1

        /** The message exists, but its file is not on the phone. */
        const val NOT_DOWNLOADED = 2

        /** `message_type` of an image, the one kind that gets a preview. */
        const val IMAGE_TYPE = 1
    }
}
