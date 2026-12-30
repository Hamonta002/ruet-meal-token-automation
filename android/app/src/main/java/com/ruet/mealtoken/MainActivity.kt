package com.ruet.mealtoken

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.History
import androidx.compose.material.icons.filled.Home
import androidx.compose.material.icons.filled.ListAlt
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Visibility
import androidx.compose.material.icons.filled.VisibilityOff
import androidx.compose.material3.IconButton
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.viewmodel.compose.viewModel
import com.ruet.mealtoken.data.AppSettings
import com.ruet.mealtoken.data.PortalDefaults
import com.ruet.mealtoken.data.computeReminderLeadMinutes
import com.ruet.mealtoken.ui.DashboardViewModel
import com.ruet.mealtoken.ui.UiState
import java.time.format.DateTimeFormatter

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            val colors = if (isSystemInDarkTheme()) darkColorScheme() else lightColorScheme()
            MaterialTheme(colorScheme = colors) {
                MealTokenRoot()
            }
        }
    }
}

@Composable
private fun MealTokenRoot(vm: DashboardViewModel = viewModel()) {
    val state by vm.state.collectAsState()
    val context = LocalContext.current
    var tab by remember { mutableIntStateOf(0) }

    val notifLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission(),
    ) { vm.refresh() }

    LaunchedEffect(Unit) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notifLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    Scaffold(
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = tab == 0,
                    onClick = { tab = 0; vm.refresh() },
                    icon = { Icon(Icons.Filled.Home, contentDescription = "Home") },
                    label = { Text("Home") },
                )
                NavigationBarItem(
                    selected = tab == 1,
                    onClick = { tab = 1; vm.refresh() },
                    icon = { Icon(Icons.Filled.ListAlt, contentDescription = "Logs") },
                    label = { Text("Logs") },
                )
                NavigationBarItem(
                    selected = tab == 2,
                    onClick = { tab = 2; vm.refresh() },
                    icon = { Icon(Icons.Filled.History, contentDescription = "History") },
                    label = { Text("History") },
                )
                NavigationBarItem(
                    selected = tab == 3,
                    onClick = { tab = 3 },
                    icon = { Icon(Icons.Filled.Settings, contentDescription = "Settings") },
                    label = { Text("Settings") },
                )
            }
        },
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding),
        ) {
            when (tab) {
                0 -> OverviewScreen(
                    state = state,
                    onBuyNow = { vm.runNow(dryRun = false) },
                    onDryRun = { vm.runNow(dryRun = true) },
                    onToggleCancel = { vm.toggleCancelUpcoming() },
                    onToggleSchedule = { vm.toggleSchedule() },
                    onTestReminder = { vm.sendTestReminder() },
                    onRefresh = { vm.pullRefresh() },
                    onOpenExactAlarmSettings = {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                            context.startActivity(
                                Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM).apply {
                                    data = Uri.parse("package:${context.packageName}")
                                }
                            )
                        }
                    },
                    onOpenBatterySettings = {
                        context.startActivity(
                            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                                data = Uri.parse("package:${context.packageName}")
                            }
                        )
                    },
                )

                1 -> LogsScreen(state = state, onRefresh = { vm.pullRefresh() })
                2 -> HistoryScreen(state = state, onRefresh = { vm.pullRefresh() })
                3 -> SettingsScreen(
                    state = state,
                    onSaveSettings = { updated ->
                        vm.saveSettings(updated) { msg ->
                            Toast.makeText(context, msg, Toast.LENGTH_LONG).show()
                            tab = 0
                        }
                    },
                    onSaveCredentials = { u, p -> vm.saveCredentials(u, p) },
                    onDeletePassword = { vm.deletePassword() },
                    onClearSession = { vm.clearSession() },
                )
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun OverviewScreen(
    state: UiState,
    onBuyNow: () -> Unit,
    onDryRun: () -> Unit,
    onToggleCancel: () -> Unit,
    onToggleSchedule: () -> Unit,
    onTestReminder: () -> Unit,
    onRefresh: () -> Unit,
    onOpenExactAlarmSettings: () -> Unit,
    onOpenBatterySettings: () -> Unit,
) {
    val fmt = remember { DateTimeFormatter.ofPattern("EEE dd MMM yyyy HH:mm") }
    val s = state.settings
    val leads = computeReminderLeadMinutes(s)

    PullToRefreshBox(
        isRefreshing = state.refreshing,
        onRefresh = onRefresh,
        modifier = Modifier.fillMaxSize(),
    ) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column {
                Text("RUET Meal Token", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
                Text("Standalone Android Automation", style = MaterialTheme.typography.bodySmall)
            }
            if (state.busy) {
                CircularProgressIndicator(modifier = Modifier.height(24.dp).width(24.dp), strokeWidth = 2.5.dp)
            } else {
                TextButton(onClick = onRefresh) { Text("Refresh") }
            }
        }

        if (!state.statusBanner.isNullOrBlank()) {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.secondaryContainer)) {
                Text(
                    state.statusBanner,
                    modifier = Modifier.padding(12.dp),
                    style = MaterialTheme.typography.bodyMedium,
                )
            }
        }

        if (!state.canScheduleExact && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer)) {
                Column(modifier = Modifier.padding(12.dp)) {
                    Text("Exact Alarm Permission Needed", fontWeight = FontWeight.Bold)
                    Text("Allow exact alarms so reminders & purchases trigger on the exact minute.", style = MaterialTheme.typography.bodySmall)
                    TextButton(onClick = onOpenExactAlarmSettings) { Text("Open Exact Alarm Settings") }
                }
            }
        }

        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text("Schedule Status", style = MaterialTheme.typography.labelLarge)
                Text(
                    text = if (s.scheduleEnabled) "ACTIVE • ${s.scheduleTime}" else "PAUSED / DISABLED",
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                )
                Text("Meal: ${PortalDefaults.MEAL_LABELS[s.mealType] ?: s.mealType}  •  Mode: ${if (s.purchaseMode == "auto" && s.autoModeConfirmed) "Auto (Confirmed)" else "Semi-Auto"}")
                Text("Reminders: ${if (leads.isEmpty()) "Disabled" else leads.joinToString(", ") { "${it}m" } + " before"}")
                Text("Next alarm: ${state.nextAlarm?.let { "${it.triggerAt.format(fmt)} (${it.friendlyLabel()})" } ?: "None"}")
                Text(
                    text = when {
                        state.upcomingPurchased -> "Upcoming ${state.upcomingMealDate}: Purchased ✓"
                        state.upcomingCancelled -> "Upcoming ${state.upcomingMealDate}: CANCELLED"
                        else -> "Upcoming ${state.upcomingMealDate}: Active"
                    },
                    fontWeight = FontWeight.SemiBold,
                    color = when {
                        state.upcomingCancelled -> MaterialTheme.colorScheme.error
                        else -> MaterialTheme.colorScheme.primary
                    },
                )
            }
        }

        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(
                onClick = onBuyNow,
                enabled = !state.busy && !state.upcomingPurchased,
                modifier = Modifier.weight(1f),
            ) { Text(if (state.upcomingPurchased) "Purchased ✓" else "Buy Now") }
            OutlinedButton(
                onClick = onDryRun,
                enabled = !state.busy,
                modifier = Modifier.weight(1f),
            ) { Text("Dry-Run") }
        }

        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(
                onClick = onToggleSchedule,
                modifier = Modifier.weight(1f),
            ) { Text(if (s.scheduleEnabled) "Pause Schedule" else "Enable Schedule") }
            Button(
                onClick = onToggleCancel,
                enabled = !state.upcomingPurchased,
                colors = ButtonDefaults.buttonColors(
                    containerColor = if (state.upcomingCancelled) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.error,
                ),
                modifier = Modifier.weight(1f),
            ) {
                Text(
                    when {
                        state.upcomingPurchased -> "Token Ready"
                        state.upcomingCancelled -> "Undo Cancel"
                        else -> "Cancel Upcoming"
                    }
                )
            }
        }

        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            OutlinedButton(onClick = onTestReminder, modifier = Modifier.weight(1f)) {
                Text("Test Reminder")
            }
            OutlinedButton(onClick = onOpenBatterySettings, modifier = Modifier.weight(1f)) {
                Text("Battery Setup")
            }
        }

        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text("Last Execution", style = MaterialTheme.typography.labelLarge)
                val last = state.lastExecution
                if (last == null) {
                    Text("No runs yet. Configure credentials in Settings and run a safe Dry-Run.")
                } else {
                    Text("[${last.status.uppercase()}] ${last.mealDate ?: "-"}", fontWeight = FontWeight.Bold)
                    Text(last.message, style = MaterialTheme.typography.bodySmall)
                    Text(last.startedAt.take(19).replace("T", " "), style = MaterialTheme.typography.labelSmall)
                }
            }
        }

        if (!state.passwordStored) {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.tertiaryContainer)) {
                Text(
                    "Tip: Save your RUET email & password in Settings (stored encrypted in Android Keystore). Set App Battery → Unrestricted for reliable background alarms.",
                    modifier = Modifier.padding(12.dp),
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
    }
    }
}

@Composable
private fun SettingsScreen(
    state: UiState,
    onSaveSettings: (AppSettings) -> Unit,
    onSaveCredentials: (String, String) -> Unit,
    onDeletePassword: () -> Unit,
    onClearSession: () -> Unit,
) {
    val base = state.settings
    var baseUrl by remember(base) { mutableStateOf(base.baseUrl) }
    var username by remember(base) { mutableStateOf(base.username) }
    var password by remember { mutableStateOf("") }
    var passwordVisible by remember { mutableStateOf(false) }
    var mealType by remember(base) { mutableStateOf(base.mealType) }
    var purchaseMode by remember(base) { mutableStateOf(base.purchaseMode) }
    var autoConfirmed by remember(base) { mutableStateOf(base.autoModeConfirmed) }
    var scheduleEnabled by remember(base) { mutableStateOf(base.scheduleEnabled) }
    var scheduleTime by remember(base) { mutableStateOf(base.scheduleTime) }
    var scheduleDays by remember(base) { mutableStateOf(base.scheduleDays) }
    var notificationsEnabled by remember(base) { mutableStateOf(base.notificationsEnabled) }
    var advanceEnabled by remember(base) { mutableStateOf(base.advanceNotificationsEnabled) }
    var reminderMinutesText by remember(base) { mutableStateOf(base.reminderMinutesBefore.toString()) }
    var second5 by remember(base) { mutableStateOf(base.secondReminder5Min) }
    var retryOnFailure by remember(base) { mutableStateOf(base.retryOnFailure) }
    var maxRetriesText by remember(base) { mutableStateOf(base.maxRetries.toString()) }
    var retryDelayText by remember(base) { mutableStateOf(base.retryDelaySeconds.toString()) }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("Settings & Credentials", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)

        if (!state.statusBanner.isNullOrBlank()) {
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.secondaryContainer)) {
                Text(state.statusBanner, modifier = Modifier.padding(12.dp), style = MaterialTheme.typography.bodySmall)
            }
        }

        // Credentials
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Portal Login (Android Keystore Encrypted)", fontWeight = FontWeight.Bold)
                OutlinedTextField(
                    value = baseUrl,
                    onValueChange = { baseUrl = it },
                    label = { Text("Website URL") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = username,
                    onValueChange = { username = it },
                    label = { Text("RUET Email") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = password,
                    onValueChange = { password = it },
                    label = { Text("Password (never saved in plain text)") },
                    visualTransformation = if (passwordVisible) VisualTransformation.None else PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                    trailingIcon = {
                        IconButton(onClick = { passwordVisible = !passwordVisible }) {
                            Icon(
                                imageVector = if (passwordVisible) Icons.Filled.VisibilityOff else Icons.Filled.Visibility,
                                contentDescription = if (passwordVisible) "Hide password" else "Show password",
                            )
                        }
                    },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Text(
                    if (state.passwordStored) "Password status: Encrypted & saved" else "Password status: Not saved yet",
                    style = MaterialTheme.typography.bodySmall,
                    color = if (state.passwordStored) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.error,
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = { onSaveCredentials(username, password); password = ""; passwordVisible = false }) {
                        Text("Save Password")
                    }
                    OutlinedButton(onClick = onDeletePassword) { Text("Remove") }
                    TextButton(onClick = onClearSession) { Text("Clear Cookies") }
                }
            }
        }

        // Meal & Mode
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Meal & Mode", fontWeight = FontWeight.Bold)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    PortalDefaults.VALID_MEALS.forEach { meal ->
                        FilterChip(
                            selected = mealType == meal,
                            onClick = { mealType = meal },
                            label = { Text(PortalDefaults.MEAL_LABELS[meal] ?: meal) },
                        )
                    }
                }
                Text("Purchase Mode:", style = MaterialTheme.typography.labelLarge)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    FilterChip(
                        selected = purchaseMode == "semi_auto",
                        onClick = { purchaseMode = "semi_auto" },
                        label = { Text("Semi-Auto") },
                    )
                    FilterChip(
                        selected = purchaseMode == "auto",
                        onClick = { purchaseMode = "auto" },
                        label = { Text("Fully Automatic") },
                    )
                }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(checked = autoConfirmed, onCheckedChange = { autoConfirmed = it })
                    Text(
                        "I confirm automated prepaid Dining Wallet purchases are allowed and authorize unattended submission.",
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
        }

        // Schedule & Custom Reminders
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Schedule & Reminders", fontWeight = FontWeight.Bold)
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Enable Daily Background Schedule")
                    Switch(checked = scheduleEnabled, onCheckedChange = { scheduleEnabled = it })
                }
                OutlinedTextField(
                    value = scheduleTime,
                    onValueChange = { scheduleTime = it },
                    label = { Text("Purchase Time (24h HH:MM)") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(modifier = Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    PortalDefaults.VALID_WEEKDAYS.forEach { day ->
                        FilterChip(
                            selected = day in scheduleDays,
                            onClick = {
                                scheduleDays = if (day in scheduleDays) scheduleDays - day else scheduleDays + day
                            },
                            label = { Text(day.uppercase()) },
                        )
                    }
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Notifications Enabled")
                    Switch(checked = notificationsEnabled, onCheckedChange = { notificationsEnabled = it })
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Advance Reminder Before Purchase")
                    Switch(checked = advanceEnabled, onCheckedChange = { advanceEnabled = it })
                }
                OutlinedTextField(
                    value = reminderMinutesText,
                    onValueChange = { reminderMinutesText = it.filter { ch -> ch.isDigit() } },
                    label = { Text("Lead time in minutes (1–1440)") },
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    PortalDefaults.REMINDER_PRESETS.forEach { preset ->
                        FilterChip(
                            selected = reminderMinutesText == preset.toString(),
                            onClick = { reminderMinutesText = preset.toString() },
                            label = { Text("${preset}m") },
                        )
                    }
                }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(checked = second5, onCheckedChange = { second5 = it })
                    Text("Also send a second reminder 5 minutes before purchase", style = MaterialTheme.typography.bodySmall)
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Retry Temporary Network Errors")
                    Switch(checked = retryOnFailure, onCheckedChange = { retryOnFailure = it })
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = maxRetriesText,
                        onValueChange = { maxRetriesText = it.filter { ch -> ch.isDigit() } },
                        label = { Text("Max Retries (0-5)") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedTextField(
                        value = retryDelayText,
                        onValueChange = { retryDelayText = it.filter { ch -> ch.isDigit() } },
                        label = { Text("Delay (sec)") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        }

        Button(
            onClick = {
                val updated = AppSettings(
                    baseUrl = baseUrl.trim(),
                    username = username.trim(),
                    mealType = mealType,
                    purchaseMode = purchaseMode,
                    autoModeConfirmed = autoConfirmed,
                    scheduleEnabled = scheduleEnabled,
                    scheduleTime = scheduleTime.trim(),
                    scheduleDays = scheduleDays,
                    skipHolidays = false,
                    holidays = emptySet(),
                    notificationsEnabled = notificationsEnabled,
                    advanceNotificationsEnabled = advanceEnabled,
                    reminderMinutesBefore = reminderMinutesText.toIntOrNull() ?: -1,
                    secondReminder5Min = second5,
                    retryOnFailure = retryOnFailure,
                    maxRetries = maxRetriesText.toIntOrNull() ?: -1,
                    retryDelaySeconds = retryDelayText.toIntOrNull() ?: -1,
                )
                onSaveSettings(updated)
            },
            modifier = Modifier.fillMaxWidth().height(48.dp),
        ) { Text("Save Settings & Sync Alarms") }

        Spacer(modifier = Modifier.height(12.dp))
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun HistoryScreen(state: UiState, onRefresh: () -> Unit) {
    var mode by remember { mutableIntStateOf(0) }
    PullToRefreshBox(
        isRefreshing = state.refreshing,
        onRefresh = onRefresh,
        modifier = Modifier.fillMaxSize(),
    ) {
    Column(modifier = Modifier.fillMaxSize().padding(16.dp)) {
        Text("History", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
        Spacer(modifier = Modifier.height(8.dp))
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            FilterChip(selected = mode == 0, onClick = { mode = 0 }, label = { Text("Purchases") })
            FilterChip(selected = mode == 1, onClick = { mode = 1 }, label = { Text("Executions") })
            FilterChip(selected = mode == 2, onClick = { mode = 2 }, label = { Text("Notifications") })
        }
        Spacer(modifier = Modifier.height(8.dp))
        LazyColumn(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            when (mode) {
                0 -> items(state.purchases) { p ->
                    Card(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(12.dp)) {
                            Text("${p.mealDate} • ${p.mealType} • ${p.status}", fontWeight = FontWeight.Bold)
                            Text(
                                "Price: ${p.price?.let { "Tk %.2f".format(it) } ?: "-"} | Bal after: ${p.balanceAfter?.let { "Tk %.2f".format(it) } ?: "-"} | ${p.source}",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            val detail = p.portalReference ?: p.note
                            if (!detail.isNullOrBlank()) Text(detail, style = MaterialTheme.typography.labelSmall)
                        }
                    }
                }

                1 -> items(state.executions) { e ->
                    Card(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(12.dp)) {
                            Text("[${e.status}] ${e.mealDate ?: "-"} (${e.triggerSource}/${e.mode})", fontWeight = FontWeight.Bold)
                            Text(e.message, style = MaterialTheme.typography.bodySmall)
                            Text("${e.startedAt.take(19).replace("T", " ")} • tries=${e.attempts}", style = MaterialTheme.typography.labelSmall)
                        }
                    }
                }

                else -> items(state.notifications) { n ->
                    Card(modifier = Modifier.fillMaxWidth()) {
                        Column(modifier = Modifier.padding(12.dp)) {
                            Text("${n.title} (${if (n.delivered) "sent" else "blocked"})", fontWeight = FontWeight.Bold)
                            Text(n.message, style = MaterialTheme.typography.bodySmall)
                            Text("${n.createdAt.take(19).replace("T", " ")} • ${n.eventType}", style = MaterialTheme.typography.labelSmall)
                        }
                    }
                }
            }
        }
    }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun LogsScreen(state: UiState, onRefresh: () -> Unit) {
    PullToRefreshBox(
        isRefreshing = state.refreshing,
        onRefresh = onRefresh,
        modifier = Modifier.fillMaxSize(),
    ) {
    Column(modifier = Modifier.fillMaxSize().padding(16.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text("Event Logs", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
            TextButton(onClick = onRefresh) { Text("Refresh") }
        }
        Spacer(modifier = Modifier.height(6.dp))
        LazyColumn(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            items(state.events) { ev ->
                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.padding(10.dp)) {
                        Text(
                            "${ev.createdAt.take(19).replace("T", " ")} | ${ev.level} | ${ev.eventType}",
                            style = MaterialTheme.typography.labelSmall,
                            fontFamily = FontFamily.Monospace,
                            fontWeight = FontWeight.Bold,
                        )
                        Text(ev.message, style = MaterialTheme.typography.bodySmall, fontFamily = FontFamily.Monospace)
                    }
                }
            }
        }
    }
    }
}
