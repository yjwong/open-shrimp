package place.wong.shrimp.companion.ui.whatsapp

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.selectable
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.Checkbox
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import place.wong.shrimp.companion.data.ReadAllowlist
import place.wong.shrimp.companion.data.WhatsAppChat
import place.wong.shrimp.companion.data.WhatsAppChats

/**
 * Chooses which WhatsApp chats an agent may ask to read.
 *
 * A separate screen from the chat picker because it answers a separate
 * question. A tick there streams every new message of a chat to the host; a
 * tick here lets an agent ask for a window of a chat, behind an approval card
 * in Telegram each time. Putting both on one checkbox would make one consent
 * read as the other.
 *
 * Each row's checkbox shows [ReadAllowlist.allows] for that chat, the same
 * function a read is decided by, so what the screen says is what a read gets.
 * A chat refused by a toggle rather than by its own entry shows unticked and
 * cannot be ticked; the toggle is where to change it.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ReadAllowlistScreen(
    onBack: () -> Unit,
    vm: ReadAllowlistViewModel = viewModel(),
) {
    val state by vm.state.collectAsStateWithLifecycle()
    val allowlist by vm.allowlist.collectAsStateWithLifecycle()

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Agent reads") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
            )
        },
    ) { padding ->
        Column(modifier = Modifier.padding(padding).fillMaxSize()) {
            Settings(
                allowlist = allowlist,
                onMode = vm::setMode,
                onGroups = vm::setIncludeGroups,
                onArchived = vm::setIncludeArchived,
            )
            if (allowlist.mode != ReadAllowlist.Mode.OFF) {
                HorizontalDivider(modifier = Modifier.padding(top = 8.dp))
                Box(modifier = Modifier.fillMaxWidth().weight(1f)) {
                    when (val current = state) {
                        is ChatsState.Loading -> Busy(current.step)
                        is ChatsState.Failed -> Failed(current.message, vm::load)
                        is ChatsState.Ready -> Column(modifier = Modifier.fillMaxSize()) {
                            Chats(current.listed, allowlist, vm::toggle)
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun Settings(
    allowlist: ReadAllowlist,
    onMode: (ReadAllowlist.Mode) -> Unit,
    onGroups: (Boolean) -> Unit,
    onArchived: (Boolean) -> Unit,
) {
    Column(
        modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(
            "When an agent asks to read a chat, you approve it in Telegram and this phone " +
                "checks it against these settings. Chats refused here are never listed or read.",
            style = MaterialTheme.typography.bodySmall,
        )
        ModeRow("Every chat except the ones you untick", ReadAllowlist.Mode.EVERYTHING_EXCEPT, allowlist.mode, onMode)
        ModeRow("Only the chats you tick", ReadAllowlist.Mode.ONLY_THESE, allowlist.mode, onMode)
        ModeRow("Off: refuse every read", ReadAllowlist.Mode.OFF, allowlist.mode, onMode)
        // The toggles only mean something under "every chat except"; under
        // "only these" a ticked chat is readable whatever its kind.
        if (allowlist.mode == ReadAllowlist.Mode.EVERYTHING_EXCEPT) {
            ToggleRow("Include groups", allowlist.includeGroups, onGroups)
            ToggleRow("Include archived chats", allowlist.includeArchived, onArchived)
        }
    }
}

@Composable
private fun ModeRow(
    label: String,
    mode: ReadAllowlist.Mode,
    current: ReadAllowlist.Mode,
    onMode: (ReadAllowlist.Mode) -> Unit,
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .selectable(selected = mode == current, onClick = { onMode(mode) }, role = Role.RadioButton),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        RadioButton(selected = mode == current, onClick = null)
        Text(label, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.padding(start = 8.dp))
    }
}

@Composable
private fun ToggleRow(label: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, style = MaterialTheme.typography.bodyMedium)
        Switch(checked = checked, onCheckedChange = onChange)
    }
}

@Composable
private fun ColumnScope.Chats(
    listed: WhatsAppChats,
    allowlist: ReadAllowlist,
    onToggle: (String) -> Unit,
) {
    val chats = listed.chats
    var search by rememberSaveable { mutableStateOf("") }
    val matching = remember(chats, search) { chats.filter { it.matches(search) } }
    val readable = remember(chats, allowlist) { chats.count(allowlist::allows) }

    Column(
        modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        OutlinedTextField(
            value = search,
            onValueChange = { search = it },
            label = { Text("Search by name or number") },
            singleLine = true,
            trailingIcon = {
                if (search.isNotEmpty()) {
                    IconButton(onClick = { search = "" }) {
                        Icon(Icons.Filled.Close, contentDescription = "Clear the search")
                    }
                }
            },
            modifier = Modifier.fillMaxWidth(),
        )
        Text(
            buildString {
                append("$readable of ${chats.size} chats can be read")
                if (listed.omitted > 0) append(" · ${listed.omitted} older chats are not listed here")
            },
            style = MaterialTheme.typography.bodySmall,
        )
    }

    LazyColumn(modifier = Modifier.fillMaxWidth().weight(1f)) {
        items(matching, key = { it.rowId }) { chat ->
            val excludedBy = excludedBy(chat, allowlist)
            AllowRow(
                chat = chat,
                checked = allowlist.allows(chat),
                enabled = excludedBy == null,
                note = excludedBy,
                onToggle = { onToggle(chat.jid) },
            )
        }
    }
}

/**
 * The toggle that refuses *chat* as a class, or null when its own entry
 * decides. Only "every chat except" has toggles.
 */
private fun excludedBy(chat: WhatsAppChat, allowlist: ReadAllowlist): String? {
    if (allowlist.mode != ReadAllowlist.Mode.EVERYTHING_EXCEPT) return null
    return when {
        chat.isGroup && !allowlist.includeGroups -> "Groups are off"
        chat.archived && !allowlist.includeArchived -> "Archived chats are off"
        else -> null
    }
}

@Composable
private fun AllowRow(
    chat: WhatsAppChat,
    checked: Boolean,
    enabled: Boolean,
    note: String?,
    onToggle: () -> Unit,
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(enabled = enabled, onClick = onToggle)
            .padding(horizontal = 8.dp, vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Checkbox(checked = checked, onCheckedChange = { onToggle() }, enabled = enabled)
        Column(modifier = Modifier.weight(1f).padding(start = 8.dp)) {
            Text(
                chat.label,
                style = MaterialTheme.typography.bodyLarge,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
            Text(
                detail(chat, note),
                style = MaterialTheme.typography.bodySmall,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
        }
    }
}

/** What kind of chat this is, its number when the label is a name, and why it is greyed out. */
private fun detail(chat: WhatsAppChat, note: String?): String {
    val parts = ArrayList<String>(4)
    if (chat.isGroup) parts.add("Group")
    if (chat.archived) parts.add("Archived")
    if (chat.name != null) chat.phone?.let(parts::add)
    note?.let(parts::add)
    return parts.joinToString(" · ")
}
