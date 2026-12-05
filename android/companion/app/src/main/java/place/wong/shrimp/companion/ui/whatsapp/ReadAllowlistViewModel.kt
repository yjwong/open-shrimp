package place.wong.shrimp.companion.ui.whatsapp

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import place.wong.shrimp.companion.data.Prefs
import place.wong.shrimp.companion.data.ReadAllowlist
import place.wong.shrimp.companion.data.WhatsAppReader

/**
 * The read allowlist being edited, and the chat list it is edited against.
 *
 * The lease is held for the screen's lifetime for the reason
 * [WhatsAppChatsViewModel] gives. Unlike that screen, every setting here is
 * usable without the list: the mode and the two toggles say nothing about any
 * one chat, so a phone whose root reader will not start can still turn reads
 * off.
 *
 * Every change is written through as it is made. The FCM service reads the
 * stored allowlist on each request, and a chat ticked off here has to be
 * refused by a read that lands a second later, not after the screen closes.
 */
class ReadAllowlistViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = Prefs(app)
    private val lease = WhatsAppReader.acquire(app)

    private val _state = MutableStateFlow<ChatsState>(ChatsState.Loading(STEP_CONNECT))
    val state: StateFlow<ChatsState> = _state.asStateFlow()

    private val _allowlist = MutableStateFlow(prefs.readAllowlist)
    val allowlist: StateFlow<ReadAllowlist> = _allowlist.asStateFlow()

    /** Serialises the stored allowlist against rapid taps. */
    private val writes = Mutex()

    init {
        load()
    }

    fun load() {
        _state.value = ChatsState.Loading(STEP_CONNECT)
        viewModelScope.launch(Dispatchers.IO) {
            try {
                val reader = lease.reader()
                _state.value = ChatsState.Loading(STEP_SNAPSHOT)
                reader.refresh()
                _state.value = ChatsState.Loading(STEP_LIST)
                _state.value = ChatsState.Ready(reader.chats())
            } catch (e: Exception) {
                _state.value = ChatsState.Failed(e.message ?: "The chat list could not be read")
            }
        }
    }

    fun setMode(mode: ReadAllowlist.Mode) = update { it.copy(mode = mode) }

    fun setIncludeGroups(on: Boolean) = update { it.copy(includeGroups = on) }

    fun setIncludeArchived(on: Boolean) = update { it.copy(includeArchived = on) }

    /**
     * Flip one chat in the list the current mode reads from: the deny list
     * under "Everything except", the allow list under "Only these". The other
     * list is left as it is, so switching modes back finds it where it was.
     */
    fun toggle(jid: String) = update { current ->
        when (current.mode) {
            ReadAllowlist.Mode.EVERYTHING_EXCEPT -> current.copy(denied = current.denied.flip(jid))
            ReadAllowlist.Mode.ONLY_THESE -> current.copy(allowed = current.allowed.flip(jid))
            ReadAllowlist.Mode.OFF -> current
        }
    }

    private fun update(change: (ReadAllowlist) -> ReadAllowlist) {
        _allowlist.value = change(_allowlist.value)
        viewModelScope.launch(Dispatchers.IO) {
            // What is written is the current state rather than the state at
            // the tap that queued this, so whichever write lands last lands
            // the truth.
            writes.withLock { prefs.saveReadAllowlist(_allowlist.value) }
        }
    }

    override fun onCleared() {
        lease.close()
    }

    private companion object {
        const val STEP_CONNECT = "Starting the root reader"
        const val STEP_SNAPSHOT = "Copying the message store"
        const val STEP_LIST = "Reading the chat list"

        fun Set<String>.flip(jid: String): Set<String> = if (jid in this) this - jid else this + jid
    }
}
