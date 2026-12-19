package place.wong.shrimp.companion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import place.wong.shrimp.companion.data.IWhatsAppReader
import place.wong.shrimp.companion.data.ImageDownscale
import place.wong.shrimp.companion.data.LogStore
import place.wong.shrimp.companion.data.Prefs
import place.wong.shrimp.companion.data.ReadAllowlist
import place.wong.shrimp.companion.data.ReadSpec
import place.wong.shrimp.companion.data.ServerApi
import place.wong.shrimp.companion.data.WhatsAppContacts
import place.wong.shrimp.companion.data.WhatsAppMedia
import place.wong.shrimp.companion.data.WhatsAppQuery
import place.wong.shrimp.companion.data.WhatsAppReader

/**
 * Answers one on-demand conversation read from the host, woken by FCM.
 *
 * The push carries a request id and nothing else, so chat names and JIDs never
 * transit Google. The work is a signed `GET /api/reads/{id}` for the spec, a
 * decision against the phone's [ReadAllowlist], a read through the root
 * reader, and a signed `POST` of the result or of the refusal. A refused read
 * never opens the store when the refusal does not depend on it, and a chat
 * the store shows to be refused is answered `not_allowed` with nothing of it
 * attached: content leaves the phone only for a chat the allowlist passes, or,
 * for a message's file, a chat the feed already streams.
 *
 * `shortService` rather than `dataSync` or `specialUse`. The host stops
 * waiting 30 s after the push for the claim and 90 s after the claim for the
 * answer, so the system's three-minute budget for the type covers every read
 * the host would still accept, and the type needs no permission beyond
 * FOREGROUND_SERVICE and spends none of the six-hour daily dataSync budget the
 * forwarding services draw on. It is also a type a high-priority FCM message
 * is allowed to start from the background.
 *
 * The ongoing notification names the chat being read, and a second one is
 * left behind for every request saying what was sent or refused. That record
 * is the phone's account of what the host has read; it carries a chat's name
 * and a count, never message text.
 */
class ConversationReadService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val api = ServerApi()
    private val main = Handler(Looper.getMainLooper())

    /**
     * Requests still being served, and the newest start id. Both are touched
     * on the main thread only, so a request arriving as the last one finishes
     * cannot have the service stopped underneath it.
     */
    private var active = 0
    private var lastStartId = 0

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Every startForegroundService must be answered with startForeground,
        // the malformed start included, or the system kills the process.
        goForeground(ongoing("OpenShrimp is reading WhatsApp"))
        lastStartId = startId
        val requestId = intent?.getStringExtra(EXTRA_REQUEST_ID)
        if (requestId.isNullOrEmpty()) {
            if (active == 0) finish()
            return START_NOT_STICKY
        }
        active += 1
        scope.launch {
            try {
                serve(requestId)
            } finally {
                main.post(::requestDone)
            }
        }
        // A read the process died during is not resumed: the host's deadline
        // has run out long before a restart would get to it.
        return START_NOT_STICKY
    }

    /**
     * The `shortService` budget is spent; stop now.
     *
     * The system kills a short service that is still running a few seconds
     * after this, so nothing is posted from here. Cancelling the scope stops
     * any request at its next suspension point, before it answers; one still
     * inside a Binder call finishes that call, releases its lease and stops
     * there. The host's own result deadline is what answers the agent.
     */
    override fun onTimeout(startId: Int, fgsType: Int) = timedOut()

    override fun onTimeout(startId: Int) = timedOut()

    private fun timedOut() {
        LogStore.add("Conversation read: the system's time for it ran out")
        scope.cancel()
        // Unconditionally, not up to the newest start id: the scope is gone,
        // so a request that arrived since could not be served by this
        // instance anyway, and a fresh start makes a fresh one.
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }

    private fun requestDone() {
        active -= 1
        if (active <= 0) finish()
    }

    private fun finish() {
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf(lastStartId)
    }

    /** What a request ends with: the body posted, and the line left in the shade. */
    private data class Outcome(val body: String, val record: String)

    /**
     * Claim the request, answer it, and leave a record of what was answered.
     *
     * A request that cannot be claimed gets no answer at all: 409 and 410
     * mean the host is no longer waiting on this phone, and a failed fetch
     * leaves nothing to answer with.
     */
    private suspend fun serve(requestId: String) {
        val (baseUrl, deviceId) = Prefs(this).pairedServer ?: run {
            LogStore.add("Conversation read: not paired, so the request was ignored")
            return
        }
        val claimed = try {
            api.claimRead(baseUrl, deviceId, requestId)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            LogStore.add("Conversation read: ${e.message ?: "the request could not be fetched"}")
            return
        }
        val spec = claimed ?: run {
            LogStore.add("Conversation read: claimed by another device or expired")
            return
        }
        val outcome = try {
            answer(spec) { id, offset, bytes, size, mimeType, name ->
                api.uploadAttachmentPart(baseUrl, deviceId, requestId, id, offset, bytes, size, mimeType, name)
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            // No root, no store, a reader that threw: the host is told the
            // phone could not do it, in the reader's own words, which name a
            // condition and never a message.
            val detail = e.message ?: e.javaClass.simpleName
            Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, detail),
                "A WhatsApp read failed: $detail",
            )
        }
        try {
            if (!api.answerRead(baseUrl, deviceId, requestId, outcome.body)) {
                LogStore.add("Conversation read: the host stopped waiting before the answer arrived")
                return
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            LogStore.add("Conversation read: ${e.message ?: "the answer could not be sent"}")
            return
        }
        LogStore.add("Conversation read: ${outcome.record}")
        record(requestId, outcome.record)
    }

    /**
     * Sends one part of a file to the host ahead of the answer that names it;
     * false when the host has stopped waiting.
     */
    private fun interface UploadPart {
        suspend fun upload(
            id: String,
            offset: Long,
            bytes: ByteArray,
            size: Long,
            mimeType: String,
            name: String?,
        ): Boolean
    }

    private suspend fun answer(spec: ReadSpec, uploadPart: UploadPart): Outcome {
        if (spec.source != SOURCE_WHATSAPP) {
            return Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "This phone reads only WhatsApp"),
                "Refused a read from an unknown source",
            )
        }
        // Read afresh for every request, so a chat refused a moment ago is
        // refused now.
        val allowlist = Prefs(this).readAllowlist
        return when (spec.op) {
            ReadSpec.OP_LIST -> list(spec, allowlist)
            ReadSpec.OP_READ -> read(spec, allowlist)
            ReadSpec.OP_ATTACHMENTS -> attachments(spec, allowlist, uploadPart)
            else -> Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "Unknown read operation"),
                "Refused a read the phone does not understand",
            )
        }
    }

    /**
     * List the chats the query picks out that the allowlist would let the
     * host read, most recent first.
     *
     * The allowlist runs before the limit, so a refused chat neither shows nor
     * takes a place an allowed one could have had. `omitted` counts allowed
     * matches past the limit, plus whatever matches the reader's transaction
     * budget left unread; those were never seen here, so the allowlist cannot
     * have been asked about them.
     */
    private fun list(spec: ReadSpec, allowlist: ReadAllowlist): Outcome {
        if (allowlist.mode == ReadAllowlist.Mode.OFF) return refused("Refused to list WhatsApp chats")
        publish("OpenShrimp is listing WhatsApp chats")
        WhatsAppReader.acquire(this).use { lease ->
            val reader = lease.reader()
            reader.refresh()
            val found = reader.findChats(spec.query)
            val allowed = found.chats.filter(allowlist::allows)
            val kept = allowed.take(spec.limit.coerceIn(1, MAX_LIST_CHATS))
            val omitted = allowed.size - kept.size + found.omitted
            return Outcome(
                ServerApi.readListBody(kept, omitted),
                "Listed ${kept.size} WhatsApp chats",
            )
        }
    }

    /**
     * Read one chat, if the allowlist passes it as the store describes it.
     *
     * Checked twice. First on the JID alone, with the chat taken as not
     * archived: archived is the only attribute that can turn an allowed chat
     * into a refused one, so a chat refused here is refused whatever the
     * store says, and the root reader is never started for it. Then against
     * `chat.archived` as read, before anything is posted.
     */
    private fun read(spec: ReadSpec, allowlist: ReadAllowlist): Outcome {
        val jid = spec.conversationId?.takeIf { it.isNotEmpty() }
            ?: return Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "The request names no conversation"),
                "Refused a read that named no chat",
            )
        val isGroup = ReadAllowlist.isGroup(jid)
        val shown = WhatsAppContacts.phone(jid) ?: jid
        if (!allowlist.allows(jid, isGroup, archived = false)) return refused("Refused to read $shown")
        publish("OpenShrimp is reading: $shown")
        WhatsAppReader.acquire(this).use { lease ->
            val reader = lease.reader()
            reader.refresh()
            val limit = spec.limit.coerceIn(1, WhatsAppQuery.HANDOVER_MESSAGES)
            val chat = reader.readChat(jid, spec.after?.takeIf { it >= 0 } ?: NO_AFTER, limit)
                ?: return Outcome(
                    ServerApi.readErrorBody(ReadSpec.NOT_FOUND),
                    "Asked to read a WhatsApp chat this phone does not have",
                )
            val label = chat.subject ?: chat.name ?: shown
            if (!allowlist.allows(jid, isGroup, chat.archived)) return refused("Refused to read $label (archived)")
            publish("OpenShrimp is reading: $label")
            return Outcome(
                ServerApi.readChatBody(chat),
                "Sent ${chat.messages.size} messages from $label",
            )
        }
    }

    /**
     * Send the files of named messages from one chat: each file untouched,
     * in parts through *uploadPart*, and for an image a downscaled preview in
     * the answer.
     *
     * A chat's files may leave the phone if the read allowlist passes the
     * chat, or if the chat is in the feed selection: that selection already
     * streams the chat's messages to the host, and a file is part of one.
     * A chat handed over once and in neither is refused, because nothing on
     * the phone records that handover.
     *
     * Decided per message against the chat the store finds it in, before a
     * byte of the file is read, and one refused message refuses the whole
     * request.
     */
    private suspend fun attachments(
        spec: ReadSpec,
        allowlist: ReadAllowlist,
        uploadPart: UploadPart,
    ): Outcome {
        val jid = spec.conversationId?.takeIf { it.isNotEmpty() }
            ?: return Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "The request names no conversation"),
                "Refused a file read that named no chat",
            )
        val ids = spec.messageIds.distinct()
        if (ids.isEmpty() || ids.size > MAX_ATTACHMENTS) {
            return Outcome(
                ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "A file read names 1 to $MAX_ATTACHMENTS messages"),
                "Refused a file read of ${ids.size} files",
            )
        }
        val selected = Prefs(this).whatsappChats
        val shown = WhatsAppContacts.phone(jid) ?: jid
        if (allowlist.mode == ReadAllowlist.Mode.OFF && selected.isEmpty()) {
            return refused("Refused to send files from $shown")
        }
        publish("OpenShrimp is fetching files from: $shown")
        WhatsAppReader.acquire(this).use { lease ->
            val reader = lease.reader()
            reader.refresh()
            val sent = ArrayList<String>()
            val previews = HashMap<String, ByteArray>()
            val missing = LinkedHashMap<String, String>()
            for (id in ids) {
                val found = reader.media(jid, id)
                if (found.state == WhatsAppMedia.NOT_FOUND) {
                    missing[id] = ReadSpec.ATTACHMENT_NOT_FOUND
                    continue
                }
                val chat = found.chatJid
                val allowed = chat != null && (
                    allowlist.allows(chat, ReadAllowlist.isGroup(chat), found.archived) || chat in selected
                )
                if (!allowed) return refused("Refused to send files from $shown")
                if (found.state != WhatsAppMedia.FOUND) {
                    missing[id] = ReadSpec.ATTACHMENT_NOT_DOWNLOADED
                    continue
                }
                if (found.size > ReadSpec.MAX_ATTACHMENT_BYTES) {
                    missing[id] = ReadSpec.ATTACHMENT_TOO_LARGE
                    continue
                }
                if (found.size <= 0) {
                    missing[id] = ReadSpec.ATTACHMENT_UNREADABLE
                    continue
                }
                val sending = try {
                    send(reader, jid, id, found, uploadPart, previews)
                } catch (e: IllegalStateException) {
                    // The file went away or could not be read part way
                    // through. Whatever reached the host stays incomplete
                    // and is deleted there once the answer lists it missing.
                    Sending.UNREADABLE
                }
                when (sending) {
                    Sending.SENT -> sent += id
                    Sending.UNREADABLE -> missing[id] = ReadSpec.ATTACHMENT_UNREADABLE
                    // The answer meets the same 410, and serve says so.
                    Sending.HOST_GONE -> return Outcome(
                        ServerApi.readErrorBody(ReadSpec.UNAVAILABLE, "The host stopped waiting"),
                        "Stopped sending files from $shown: the host stopped waiting",
                    )
                }
            }
            return Outcome(
                ServerApi.readAttachmentsBody(sent, previews, missing),
                "Sent ${sent.size} of ${ids.size} files from $shown",
            )
        }
    }

    private enum class Sending { SENT, UNREADABLE, HOST_GONE }

    /**
     * Upload the file *found* describes, part by part, and for an image put
     * its preview in *previews*.
     *
     * An image small enough to decode is read whole once, because the
     * preview needs every byte of it, and its parts are cut from that. Any
     * other file is read one part at a time, so a 200 MB video costs the
     * heap one part.
     */
    private suspend fun send(
        reader: IWhatsAppReader,
        jid: String,
        id: String,
        found: WhatsAppMedia,
        uploadPart: UploadPart,
        previews: MutableMap<String, ByteArray>,
    ): Sending {
        val size = found.size
        val mimeType = uploadMimeType(found)
        val label = found.fileName ?: "a file"
        val whole = if (found.messageType == WhatsAppMedia.IMAGE_TYPE && size <= ImageDownscale.MAX_SOURCE_BYTES) {
            readRange(reader, jid, id, 0, size.toInt())
        } else {
            null
        }
        if (whole != null) {
            if (whole.size.toLong() != size) return Sending.UNREADABLE
            ImageDownscale.jpeg(whole)?.let { previews[id] = it }
        }
        var offset = 0L
        while (offset < size) {
            val length = minOf(ReadSpec.MAX_PART_BYTES.toLong(), size - offset).toInt()
            val part = whole?.copyOfRange(offset.toInt(), offset.toInt() + length)
                ?: readRange(reader, jid, id, offset, length)
            if (part.size != length) return Sending.UNREADABLE
            if (size > ReadSpec.MAX_PART_BYTES) {
                publish("OpenShrimp is sending $label (${offset / MEGABYTE} of ${size / MEGABYTE} MB)")
            }
            if (!uploadPart.upload(id, offset, part, size, mimeType, found.fileName)) return Sending.HOST_GONE
            offset += length
        }
        return Sending.SENT
    }

    /**
     * Up to *length* bytes of the file from *offset*, in pieces that each fit
     * a Binder transaction; fewer when the file ends first.
     */
    private fun readRange(reader: IWhatsAppReader, jid: String, id: String, offset: Long, length: Int): ByteArray {
        val bytes = ByteArray(length)
        var filled = 0
        while (filled < length) {
            val want = minOf(WhatsAppReaderService.MAX_MEDIA_CHUNK, length - filled)
            val chunk = reader.mediaBytes(jid, id, offset + filled, want)
            if (chunk.isEmpty()) return bytes.copyOf(filled)
            val taken = minOf(chunk.size, length - filled)
            chunk.copyInto(bytes, filled, 0, taken)
            filled += taken
        }
        return bytes
    }

    private fun refused(record: String): Outcome =
        Outcome(ServerApi.readErrorBody(ReadSpec.NOT_ALLOWED), record)

    private fun goForeground(notification: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE)
        } else {
            // shortService does not exist before 14; below it the service runs
            // as an untyped foreground service under the manifest's type.
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    /** Say what is being read right now, on the ongoing notification. */
    private fun publish(text: String) {
        (getSystemService(NOTIFICATION_SERVICE) as? NotificationManager)
            ?.notify(NOTIFICATION_ID, ongoing(text))
    }

    /**
     * Leave a line saying what the host was given, on an id of its own so it
     * survives the ongoing notification being taken down.
     */
    private fun record(requestId: String, text: String) {
        (getSystemService(NOTIFICATION_SERVICE) as? NotificationManager)?.notify(
            RECORD_TAG,
            requestId.hashCode(),
            Notification.Builder(this, CHANNEL_ID)
                .setContentTitle("OpenShrimp WhatsApp read")
                .setContentText(text)
                .setSmallIcon(android.R.drawable.ic_menu_view)
                .setContentIntent(launchIntent())
                .setAutoCancel(true)
                .build(),
        )
    }

    private fun ongoing(text: String): Notification =
        Notification.Builder(this, CHANNEL_ID)
            .setContentTitle(text)
            .setSmallIcon(android.R.drawable.ic_menu_view)
            .setContentIntent(launchIntent())
            .setOngoing(true)
            .build()

    private fun launchIntent(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        Intent(this, MainActivity::class.java),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    private fun createNotificationChannel() {
        (getSystemService(NOTIFICATION_SERVICE) as? NotificationManager)?.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "Conversation reads", NotificationManager.IMPORTANCE_LOW),
        )
    }

    companion object {
        /**
         * Start serving *requestId*.
         *
         * Called from the FCM service, whose high-priority message is what
         * lets a foreground service start from the background at all. If the
         * system refuses anyway (the message was downgraded), the request goes
         * unclaimed and the host's 30 s claim deadline answers the agent.
         */
        fun start(context: Context, requestId: String) {
            try {
                ContextCompat.startForegroundService(
                    context,
                    Intent(context, ConversationReadService::class.java)
                        .putExtra(EXTRA_REQUEST_ID, requestId),
                )
            } catch (e: IllegalStateException) {
                // ForegroundServiceStartNotAllowedException is one of these.
                LogStore.add("Conversation read: the system would not start the reader (${e.message})")
            }
        }

        private const val EXTRA_REQUEST_ID = "request_id"
        private const val SOURCE_WHATSAPP = "whatsapp"

        /** What [place.wong.shrimp.companion.data.IWhatsAppReader.readChat] takes as no floor. */
        private const val NO_AFTER = -1L

        /**
         * Ceiling on one listing. The host asks for 50 by default; this only
         * keeps a malformed limit from asking for every chat on the phone.
         */
        private const val MAX_LIST_CHATS = 500

        /**
         * Files one answer carries. Mirrors `MAX_ATTACHMENTS_PER_READ` in the
         * host's `open_shrimp/events/whatsapp.py`, sized so four previews at
         * [ImageDownscale.MAX_JPEG_BYTES] fit the host's 4 MB answer body.
         */
        private const val MAX_ATTACHMENTS = 4

        private const val MEGABYTE = 1024L * 1024

        /** `type/subtype`, as the host accepts a file's MIME type. */
        private val MIME_TYPE = Regex("[a-z]+/[A-Za-z0-9][A-Za-z0-9.+_-]{0,126}")

        /**
         * What a file is uploaded as: WhatsApp's own MIME type with any
         * parameters dropped (a voice note is `audio/ogg; codecs=opus`), or a
         * fallback when the row lost it. Every image WhatsApp receives is a
         * JPEG.
         */
        fun uploadMimeType(found: WhatsAppMedia): String {
            val bare = found.mimeType?.substringBefore(';')?.trim()?.lowercase()
            return when {
                bare != null && MIME_TYPE.matches(bare) -> bare
                found.messageType == WhatsAppMedia.IMAGE_TYPE -> "image/jpeg"
                else -> "application/octet-stream"
            }
        }

        private const val CHANNEL_ID = "conversation_reads"
        private const val RECORD_TAG = "conversation_read"

        // 44-47 are the forwarding, port-forward, meeting recording and
        // diarization services; 48 is the debug probe; 49-50 the watcher.
        private const val NOTIFICATION_ID = 51
    }
}
