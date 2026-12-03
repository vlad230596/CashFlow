import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../models/planned_payment_model.dart';
import '../models/subscription_model.dart';
import '../providers/data_provider.dart';
import '../services/payment_calendar.dart';
import '../services/payment_schedule.dart';
import '../utils/cashflow_formatters.dart';
import 'payments_calendar_view.dart';
import 'planned_payments_screen.dart';
import 'subscriptions_screen.dart';
import 'widgets/reminder_days_field.dart';

export '../services/payment_calendar.dart' show PaymentsSection;

/// «Календарь» (default) or «Список».
enum PaymentsViewMode { calendar, list }

const paymentsViewModeKey = 'payments.viewMode';
const paymentsCalendarCollapsedKey = 'payments.calendarCollapsed';

extension PaymentsSectionLabels on PaymentsSection {
  String get title => switch (this) {
        PaymentsSection.subscriptions => 'Подписки',
        PaymentsSection.recurring => 'Регулярные',
        PaymentsSection.oneOff => 'Разовые',
      };

  String get addLabel => switch (this) {
        PaymentsSection.subscriptions => 'Подписка',
        PaymentsSection.recurring => 'Регулярный платёж',
        PaymentsSection.oneOff => 'Разовый платёж',
      };

  IconData get icon => switch (this) {
        PaymentsSection.subscriptions => Icons.autorenew_rounded,
        PaymentsSection.recurring => Icons.event_repeat_outlined,
        PaymentsSection.oneOff => Icons.event_outlined,
      };

  PlannedPaymentKind? get paymentKind => switch (this) {
        PaymentsSection.subscriptions => null,
        PaymentsSection.recurring => PlannedPaymentKind.recurring,
        PaymentsSection.oneOff => PlannedPaymentKind.oneOff,
      };
}

/// One row of the overview: a subscription or a planned payment reduced to
/// what the list shows (next due date, amount, status and reminders).
class PaymentsOverviewEntry {
  PaymentsOverviewEntry.subscription(
    SubscriptionModel this.subscription, {
    required DateTime today,
  })  : section = PaymentsSection.subscriptions,
        payment = null,
        id = subscription.id,
        name = subscription.name,
        dueDate = dateOnly(subscription.nextPaymentDate.toLocal()),
        amount = subscription.expectedAmount,
        currency = subscription.currency,
        schedule = scheduleLabel(subscription.billingInterval),
        reminderDays = subscription.effectiveReminderDays,
        remindersActive = !subscription.isArchived,
        overdue = false,
        status = _subscriptionStatus(subscription, today);

  PaymentsOverviewEntry.payment(
    PlannedPaymentModel this.payment, {
    required DateTime today,
  })  : section = paymentsSectionForKind(payment.kind),
        subscription = null,
        id = payment.id,
        name = payment.name,
        dueDate = payment.nextDueDate,
        amount = payment.expectedAmount,
        currency = payment.currency,
        schedule =
            payment.interval == null ? null : scheduleLabel(payment.interval!),
        reminderDays = payment.reminderDays,
        remindersActive = payment.isOpen,
        overdue = payment.isOverdue(today),
        status = dueStatusLabel(payment, today);

  final PaymentsSection section;
  final SubscriptionModel? subscription;
  final PlannedPaymentModel? payment;
  final int? id;
  final String name;
  final DateTime dueDate;
  final double amount;
  final String currency;
  final String? schedule;

  /// Days before [dueDate] to remind; empty means reminders are off.
  final List<int> reminderDays;

  /// False for archived and paid items: nothing is scheduled for them.
  final bool remindersActive;
  final bool overdue;
  final String? status;

  String get reminderSummary => ReminderDaysField.summary(reminderDays);

  bool matches(PaymentsSelection? selection) =>
      selection != null && selection.section == section && selection.id == id;

  static String? _subscriptionStatus(
    SubscriptionModel subscription,
    DateTime today,
  ) {
    if (subscription.isArchived) return 'В архиве';
    final days = civilDayDifference(
      today,
      dateOnly(subscription.nextPaymentDate.toLocal()),
    );
    if (days < 0) return 'Списание было ${-days} дн. назад';
    if (days == 0) return 'Списание сегодня';
    if (days == 1) return 'Списание завтра';
    return null;
  }
}

typedef PaymentsSelection = ({PaymentsSection section, int id});

/// Subscriptions, recurring and one-off payments grouped by section.
/// Current items are earliest first; history (archive, paid) latest first.
Map<PaymentsSection, List<PaymentsOverviewEntry>> buildPaymentsOverview({
  required Iterable<SubscriptionModel> subscriptions,
  required Iterable<PlannedPaymentModel> payments,
  required DateTime today,
  required bool history,
}) {
  final result = {
    for (final section in PaymentsSection.values)
      section: <PaymentsOverviewEntry>[],
  };
  for (final item in subscriptions) {
    if (item.isArchived != history) continue;
    result[PaymentsSection.subscriptions]!.add(
      PaymentsOverviewEntry.subscription(item, today: today),
    );
  }
  for (final item in payments) {
    if (item.isOpen == history) continue;
    final entry = PaymentsOverviewEntry.payment(item, today: today);
    result[entry.section]!.add(entry);
  }
  for (final list in result.values) {
    list.sort(
      (a, b) => history
          ? b.dueDate.compareTo(a.dueDate)
          : a.dueDate.compareTo(b.dueDate),
    );
  }
  return result;
}

/// «Платежи»: one list with subscriptions, recurring and one-off payments,
/// each item with its next due date and reminders.
class PaymentsHubScreen extends StatefulWidget {
  const PaymentsHubScreen({super.key});

  @override
  State<PaymentsHubScreen> createState() => PaymentsHubScreenState();
}

class PaymentsHubScreenState extends State<PaymentsHubScreen> {
  bool _history = false;
  PaymentsSelection? _selection;
  var _mode = PaymentsViewMode.calendar;
  bool _calendarCollapsed = false;

  PaymentsViewMode get mode => _mode;

  bool get calendarCollapsed => _calendarCollapsed;

  @override
  void initState() {
    super.initState();
    _restoreViewPreferences();
  }

  /// The last mode and collapsed state are remembered per device.
  Future<void> _restoreViewPreferences() async {
    try {
      final preferences = await SharedPreferences.getInstance();
      final mode = preferences.getString(paymentsViewModeKey);
      final collapsed = preferences.getBool(paymentsCalendarCollapsedKey);
      if (!mounted) return;
      setState(() {
        _mode = PaymentsViewMode.values
                .where((value) => value.name == mode)
                .firstOrNull ??
            _mode;
        _calendarCollapsed = collapsed ?? _calendarCollapsed;
      });
    } catch (_) {
      // Preferences are a convenience; the defaults work without them.
    }
  }

  Future<void> _savePreference(
    Future<bool> Function(SharedPreferences preferences) write,
  ) async {
    try {
      await write(await SharedPreferences.getInstance());
    } catch (_) {}
  }

  void selectMode(PaymentsViewMode mode) {
    if (mode == _mode) return;
    setState(() {
      _mode = mode;
      if (mode == PaymentsViewMode.calendar) _history = false;
    });
    _savePreference((p) => p.setString(paymentsViewModeKey, mode.name));
  }

  void setCalendarCollapsed(bool collapsed) {
    if (collapsed == _calendarCollapsed) return;
    setState(() => _calendarCollapsed = collapsed);
    _savePreference((p) => p.setBool(paymentsCalendarCollapsedKey, collapsed));
  }

  /// Opens a calendar or upcoming item: details always open as a page.
  Future<void> openOccurrence(PaymentOccurrence item) {
    final today = context.read<DataProvider>().businessToday;
    final entry = item.subscription != null
        ? PaymentsOverviewEntry.subscription(item.subscription!, today: today)
        : PaymentsOverviewEntry.payment(item.payment!, today: today);
    if (entry.id != null) {
      setState(() => _selection = (section: entry.section, id: entry.id!));
    }
    return _pushDetails(entry);
  }

  /// Whether archived and paid items are shown instead of current ones.
  bool get showsHistory => _history;

  PaymentsSelection? get selection => _selection;

  Future<void> openSubscription(int id) async {
    final provider = context.read<DataProvider>();
    var item = provider.subscriptions.where((s) => s.id == id).firstOrNull;
    if (item == null) {
      try {
        item = await provider.fetchSubscription(id);
      } catch (_) {
        return;
      }
    }
    if (!mounted) return;
    await _open(
      PaymentsOverviewEntry.subscription(item, today: provider.businessToday),
    );
  }

  /// [kind] is kept for callers; the stored payment decides its section.
  Future<void> openPayment(int id, [PlannedPaymentKind? kind]) async {
    final provider = context.read<DataProvider>();
    var item = provider.plannedPayments.where((p) => p.id == id).firstOrNull;
    if (item == null) {
      try {
        item = await provider.fetchPlannedPayment(id);
      } catch (_) {
        return;
      }
    }
    if (!mounted) return;
    await _open(
      PaymentsOverviewEntry.payment(item, today: provider.businessToday),
    );
  }

  Future<void> _open(PaymentsOverviewEntry entry) async {
    final history =
        entry.subscription?.isArchived ?? !(entry.payment?.isOpen ?? true);
    setState(() {
      _history = history;
      if (entry.id != null) {
        _selection = (section: entry.section, id: entry.id!);
      }
    });
    if (MediaQuery.sizeOf(context).width < 840 ||
        _mode == PaymentsViewMode.calendar) {
      await _pushDetails(entry);
    }
  }

  Future<void> _pushDetails(PaymentsOverviewEntry entry) => Navigator.of(
        context,
      ).push(MaterialPageRoute<void>(builder: (_) => _details(entry)));

  Widget _details(PaymentsOverviewEntry entry, {bool embedded = false}) {
    final subscription = entry.subscription;
    if (subscription != null) {
      return SubscriptionDetails(
        subscription: subscription,
        embedded: embedded,
        onChanged: embedded ? () => setState(() {}) : null,
      );
    }
    return PlannedPaymentDetails(
      payment: entry.payment!,
      embedded: embedded,
      onChanged: embedded ? () => setState(() {}) : null,
    );
  }

  Future<void> _addItem(PaymentsSection section) => Navigator.of(context).push(
        MaterialPageRoute<void>(
          builder: (_) => section == PaymentsSection.subscriptions
              ? const SubscriptionEditScreen()
              : PlannedPaymentEditScreen(kind: section.paymentKind!),
        ),
      );

  Future<void> _chooseNewItem() async {
    final section = await showModalBottomSheet<PaymentsSection>(
      context: context,
      showDragHandle: true,
      constraints: const BoxConstraints(maxWidth: 560),
      builder: (context) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(24, 0, 24, 8),
              child: Text(
                'Что добавить?',
                style: Theme.of(context).textTheme.titleMedium,
              ),
            ),
            for (final section in PaymentsSection.values)
              ListTile(
                key: ValueKey('payments-add-${section.name}'),
                leading: Icon(section.icon),
                title: Text(section.addLabel),
                onTap: () => Navigator.pop(context, section),
              ),
            const SizedBox(height: 8),
          ],
        ),
      ),
    );
    if (section != null && mounted) await _addItem(section);
  }

  Future<void> _editReminders(PaymentsOverviewEntry entry) =>
      showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        showDragHandle: true,
        constraints: const BoxConstraints(maxWidth: 560),
        builder: (_) => ChangeNotifierProvider.value(
          value: context.read<DataProvider>(),
          child: _ReminderSheet(entry: entry),
        ),
      );

  @override
  Widget build(BuildContext context) => Consumer<DataProvider>(
        builder: (context, provider, _) {
          final today = provider.businessToday;
          final sections = buildPaymentsOverview(
            subscriptions: provider.subscriptions,
            payments: provider.plannedPayments,
            today: today,
            history: _history,
          );
          final all = [for (final list in sections.values) ...list];
          return LayoutBuilder(
            builder: (context, constraints) {
              final expanded = constraints.maxWidth >= 840;
              final selected = expanded
                  ? (all.where((e) => e.matches(_selection)).firstOrNull ??
                      all.firstOrNull)
                  : null;
              final list = _OverviewList(
                sections: sections,
                history: _history,
                today: today,
                selected: selected,
                onTap: (entry) {
                  if (entry.id != null) {
                    setState(
                      () =>
                          _selection = (section: entry.section, id: entry.id!),
                    );
                  }
                  if (!expanded) _pushDetails(entry);
                },
                onAdd: _addItem,
                onEditReminders: _editReminders,
              );
              final calendar = _mode == PaymentsViewMode.calendar;
              return Scaffold(
                appBar: AppBar(
                  title: Text(_history ? 'Архив платежей' : 'Платежи'),
                  bottom: _ModeSwitch(selected: _mode, onChanged: selectMode),
                  actions: [
                    if (!calendar)
                      IconButton(
                        key: const ValueKey('payments-history-toggle'),
                        tooltip: _history
                            ? 'Показать текущие'
                            : 'Архив и оплаченные',
                        onPressed: () => setState(() {
                          _history = !_history;
                          _selection = null;
                        }),
                        icon: Icon(
                          _history
                              ? Icons.inventory_2
                              : Icons.inventory_2_outlined,
                        ),
                      ),
                    if (!_history)
                      Padding(
                        padding: const EdgeInsets.only(right: 12),
                        child: IconButton.filled(
                          key: const ValueKey('payments-add'),
                          tooltip: 'Добавить платёж',
                          style: IconButton.styleFrom(
                            minimumSize: const Size(44, 44),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(12),
                            ),
                          ),
                          onPressed: _chooseNewItem,
                          icon: const Icon(Icons.add),
                        ),
                      ),
                  ],
                ),
                body: SafeArea(
                  top: false,
                  child: calendar
                      ? PaymentsCalendarView(
                          collapsed: _calendarCollapsed,
                          onCollapsedChanged: setCalendarCollapsed,
                          onOpen: openOccurrence,
                        )
                      : expanded
                          ? Row(
                              children: [
                                SizedBox(width: 460, child: list),
                                const VerticalDivider(width: 1),
                                Expanded(
                                  child: selected == null
                                      ? Center(
                                          child: Text(
                                            'Выберите платёж',
                                            style: Theme.of(
                                              context,
                                            ).textTheme.titleMedium,
                                          ),
                                        )
                                      : KeyedSubtree(
                                          key: ValueKey(
                                            '${selected.section.name}-${selected.id}',
                                          ),
                                          child: _details(selected,
                                              embedded: true),
                                        ),
                                ),
                              ],
                            )
                          : Align(
                              alignment: Alignment.topCenter,
                              child: ConstrainedBox(
                                constraints:
                                    const BoxConstraints(maxWidth: 720),
                                child: list,
                              ),
                            ),
                ),
              );
            },
          );
        },
      );
}

class _ModeSwitch extends StatelessWidget implements PreferredSizeWidget {
  const _ModeSwitch({required this.selected, required this.onChanged});

  final PaymentsViewMode selected;
  final ValueChanged<PaymentsViewMode> onChanged;

  @override
  Size get preferredSize => const Size.fromHeight(56);

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.fromLTRB(16, 0, 16, 10),
        child: Align(
          alignment: Alignment.topCenter,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 560),
            child: SizedBox(
              width: double.infinity,
              child: SegmentedButton<PaymentsViewMode>(
                key: const ValueKey('payments-mode-switch'),
                showSelectedIcon: false,
                style: const ButtonStyle(
                  minimumSize: WidgetStatePropertyAll(Size(0, 44)),
                ),
                segments: const [
                  ButtonSegment(
                    value: PaymentsViewMode.calendar,
                    label: Text('Календарь',
                        key: ValueKey('payments-mode-calendar')),
                  ),
                  ButtonSegment(
                    value: PaymentsViewMode.list,
                    label: Text('Список', key: ValueKey('payments-mode-list')),
                  ),
                ],
                selected: {selected},
                onSelectionChanged: (value) => onChanged(value.first),
              ),
            ),
          ),
        ),
      );
}

class _OverviewList extends StatelessWidget {
  const _OverviewList({
    required this.sections,
    required this.history,
    required this.today,
    required this.selected,
    required this.onTap,
    required this.onAdd,
    required this.onEditReminders,
  });

  final Map<PaymentsSection, List<PaymentsOverviewEntry>> sections;
  final bool history;
  final DateTime today;
  final PaymentsOverviewEntry? selected;
  final ValueChanged<PaymentsOverviewEntry> onTap;
  final ValueChanged<PaymentsSection> onAdd;
  final ValueChanged<PaymentsOverviewEntry> onEditReminders;

  @override
  Widget build(BuildContext context) {
    final provider = context.read<DataProvider>();
    final all = [for (final list in sections.values) ...list];
    return RefreshIndicator(
      onRefresh: () => Future.wait([
        provider.fetchSubscriptions(),
        provider.fetchPlannedPayments(),
      ]),
      child: CustomScrollView(
        physics: const AlwaysScrollableScrollPhysics(),
        slivers: [
          if (!history && all.isNotEmpty)
            SliverPadding(
              padding: const EdgeInsets.fromLTRB(16, 16, 16, 0),
              sliver: SliverToBoxAdapter(
                child: _OverviewSummary(entries: all, today: today),
              ),
            ),
          for (final section in PaymentsSection.values) ...[
            SliverPadding(
              padding: const EdgeInsets.fromLTRB(20, 16, 8, 4),
              sliver: SliverToBoxAdapter(
                child: _SectionHeader(
                  section: section,
                  count: sections[section]!.length,
                  onAdd: history ? null : () => onAdd(section),
                ),
              ),
            ),
            if (sections[section]!.isEmpty)
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(20, 0, 20, 4),
                sliver: SliverToBoxAdapter(
                  child: Text(
                    _emptyText(section, history),
                    key: ValueKey('payments-empty-${section.name}'),
                    style: Theme.of(context).textTheme.bodyMedium?.copyWith(
                          color: Theme.of(context).colorScheme.onSurfaceVariant,
                        ),
                  ),
                ),
              )
            else
              SliverPadding(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                sliver: SliverList.separated(
                  itemCount: sections[section]!.length,
                  separatorBuilder: (context, index) =>
                      const SizedBox(height: 8),
                  itemBuilder: (context, index) {
                    final entry = sections[section]![index];
                    return _EntryTile(
                      entry: entry,
                      selected: selected != null &&
                          selected!.section == entry.section &&
                          selected!.id == entry.id,
                      onTap: () => onTap(entry),
                      onEditReminders: () => onEditReminders(entry),
                    );
                  },
                ),
              ),
          ],
          const SliverPadding(padding: EdgeInsets.only(bottom: 96)),
        ],
      ),
    );
  }

  static String _emptyText(PaymentsSection section, bool history) {
    if (history) {
      return section == PaymentsSection.oneOff
          ? 'Оплаченных и архивных нет'
          : 'В архиве пусто';
    }
    return switch (section) {
      PaymentsSection.subscriptions =>
        'Нет подписок. Напомним о продлении заранее.',
      PaymentsSection.recurring =>
        'Нет регулярных платежей: например, детский сад до 25 числа.',
      PaymentsSection.oneOff =>
        'Нет разовых платежей: например, страховка до 13 ноября.',
    };
  }
}

class _SectionHeader extends StatelessWidget {
  const _SectionHeader({
    required this.section,
    required this.count,
    required this.onAdd,
  });

  final PaymentsSection section;
  final int count;
  final VoidCallback? onAdd;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Row(
      key: ValueKey('payments-section-${section.name}'),
      children: [
        Icon(section.icon, size: 20, color: theme.colorScheme.primary),
        const SizedBox(width: 8),
        Text(
          section.title,
          style: theme.textTheme.titleMedium?.copyWith(
            fontWeight: FontWeight.w800,
          ),
        ),
        const SizedBox(width: 8),
        Text(
          '$count',
          style: theme.textTheme.titleSmall?.copyWith(
            color: theme.colorScheme.onSurfaceVariant,
          ),
        ),
        const Spacer(),
        if (onAdd != null)
          IconButton(
            key: ValueKey('payments-section-add-${section.name}'),
            tooltip: 'Добавить: ${section.addLabel.toLowerCase()}',
            onPressed: onAdd,
            icon: const Icon(Icons.add_circle_outline),
          )
        else
          const SizedBox(height: 48),
      ],
    );
  }
}

class _OverviewSummary extends StatelessWidget {
  const _OverviewSummary({required this.entries, required this.today});

  final List<PaymentsOverviewEntry> entries;
  final DateTime today;

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final overdue = entries.where((entry) => entry.overdue).toList();
    final totals = _sumByCurrency(
      entries.where((entry) {
        final days = civilDayDifference(today, entry.dueDate);
        // Overdue payments are still owed; a past subscription date is not.
        return days <= 30 && (days >= 0 || entry.overdue);
      }),
    );
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (overdue.isNotEmpty) ...[
              Container(
                key: const ValueKey('payments-overdue-banner'),
                width: double.infinity,
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: scheme.errorContainer,
                  borderRadius: BorderRadius.circular(12),
                ),
                child: Row(
                  children: [
                    Icon(
                      Icons.warning_amber_rounded,
                      color: scheme.onErrorContainer,
                    ),
                    const SizedBox(width: 10),
                    Expanded(
                      child: Text(
                        'Просрочено: ${overdue.length} · '
                        '${_totals(_sumByCurrency(overdue))}',
                        style: TextStyle(
                          color: scheme.onErrorContainer,
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 12),
            ],
            Text(
              'К оплате в ближайшие 30 дней',
              style: Theme.of(context).textTheme.labelLarge,
            ),
            const SizedBox(height: 4),
            Text(
              totals.isEmpty ? 'Ничего' : _totals(totals),
              key: const ValueKey('payments-30-day-total'),
              style: Theme.of(context).textTheme.headlineSmall,
            ),
          ],
        ),
      ),
    );
  }

  static Map<String, double> _sumByCurrency(
    Iterable<PaymentsOverviewEntry> entries,
  ) {
    final totals = <String, double>{};
    for (final entry in entries) {
      totals.update(
        entry.currency,
        (value) => value + entry.amount,
        ifAbsent: () => entry.amount,
      );
    }
    return totals;
  }

  static String _totals(Map<String, double> totals) => totals.entries
      .map((entry) => paymentMoneyLabel(entry.value, entry.key))
      .join(' + ');
}

class _EntryTile extends StatelessWidget {
  const _EntryTile({
    required this.entry,
    required this.selected,
    required this.onTap,
    required this.onEditReminders,
  });

  final PaymentsOverviewEntry entry;
  final bool selected;
  final VoidCallback onTap;
  final VoidCallback onEditReminders;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final overdue = entry.overdue;
    final completed = entry.payment?.isCompleted ?? false;
    final trial = entry.subscription?.kind == SubscriptionKind.trial;
    return Card(
      key: ValueKey('payments-entry-${entry.section.name}-${entry.id}'),
      color: selected ? scheme.primaryContainer : scheme.surface,
      shape: overdue
          ? RoundedRectangleBorder(
              borderRadius: BorderRadius.circular(14),
              side: BorderSide(color: scheme.error, width: 1.5),
            )
          : null,
      child: InkWell(
        onTap: onTap,
        borderRadius: BorderRadius.circular(14),
        child: Padding(
          padding: const EdgeInsets.fromLTRB(14, 12, 10, 8),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  CircleAvatar(
                    radius: 18,
                    backgroundColor: overdue
                        ? scheme.errorContainer
                        : scheme.secondaryContainer,
                    child: Icon(
                      overdue
                          ? Icons.priority_high_rounded
                          : completed
                              ? Icons.check_rounded
                              : trial
                                  ? Icons.hourglass_top_outlined
                                  : entry.section.icon,
                      size: 20,
                      color: overdue ? scheme.onErrorContainer : null,
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          entry.name,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: theme.textTheme.titleMedium,
                        ),
                        const SizedBox(height: 2),
                        Text(
                          [
                            '${entry.section == PaymentsSection.subscriptions ? '' : 'до '}'
                                '${CashFlowFormatters.calendarDate(entry.dueDate)}',
                            if (entry.schedule != null) entry.schedule!,
                          ].join(' · '),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: theme.textTheme.bodySmall,
                        ),
                        if (entry.status != null) ...[
                          const SizedBox(height: 2),
                          Text(
                            entry.status!,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: theme.textTheme.bodySmall?.copyWith(
                              color: overdue ? scheme.error : null,
                              fontWeight: overdue ? FontWeight.w700 : null,
                            ),
                          ),
                        ],
                      ],
                    ),
                  ),
                  const SizedBox(width: 8),
                  Text(
                    paymentMoneyLabel(entry.amount, entry.currency),
                    style: theme.textTheme.titleMedium?.copyWith(
                      fontWeight: FontWeight.w800,
                    ),
                  ),
                ],
              ),
              if (entry.remindersActive)
                Padding(
                  padding: const EdgeInsets.only(left: 44, top: 2),
                  child: _ReminderButton(entry: entry, onTap: onEditReminders),
                ),
            ],
          ),
        ),
      ),
    );
  }
}

class _ReminderButton extends StatelessWidget {
  const _ReminderButton({required this.entry, required this.onTap});

  final PaymentsOverviewEntry entry;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final off = entry.reminderDays.isEmpty;
    return TextButton.icon(
      key: ValueKey('payments-reminder-${entry.section.name}-${entry.id}'),
      onPressed: onTap,
      style: TextButton.styleFrom(
        visualDensity: VisualDensity.compact,
        padding: const EdgeInsets.symmetric(horizontal: 8),
        foregroundColor: off ? scheme.onSurfaceVariant : scheme.primary,
      ),
      icon: Icon(
        off
            ? Icons.notifications_off_outlined
            : Icons.notifications_active_outlined,
        size: 18,
      ),
      label: Text(
        off ? 'Без напоминаний' : entry.reminderSummary,
        maxLines: 1,
        overflow: TextOverflow.ellipsis,
      ),
    );
  }
}

/// Edits only the reminder days of one item and saves them right away.
class _ReminderSheet extends StatefulWidget {
  const _ReminderSheet({required this.entry});

  final PaymentsOverviewEntry entry;

  @override
  State<_ReminderSheet> createState() => _ReminderSheetState();
}

class _ReminderSheetState extends State<_ReminderSheet> {
  late List<int> _days = widget.entry.reminderDays.toList();
  bool _saving = false;

  bool get _subscription =>
      widget.entry.section == PaymentsSection.subscriptions;

  @override
  Widget build(BuildContext context) {
    final provider = context.read<DataProvider>();
    final entry = widget.entry;
    return SafeArea(
      child: SingleChildScrollView(
        padding: const EdgeInsets.fromLTRB(24, 0, 24, 16),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(entry.name, style: Theme.of(context).textTheme.titleLarge),
            const SizedBox(height: 4),
            Text(
              '${_subscription ? 'Следующее списание' : 'Срок оплаты'}: '
              '${CashFlowFormatters.calendarDate(entry.dueDate)}',
            ),
            const SizedBox(height: 16),
            ReminderDaysField(
              value: _days,
              // A subscription without days falls back to default reminders.
              allowEmpty: !_subscription,
              onChanged: (value) => setState(() => _days = value),
              footer: provider.supportsReminders
                  ? const ExactReminderHint()
                  : Padding(
                      padding: const EdgeInsets.only(top: 6),
                      child: Text(
                        'Уведомления приходят только в приложении на Android.',
                        style: Theme.of(context).textTheme.bodySmall,
                      ),
                    ),
            ),
            const SizedBox(height: 20),
            Row(
              mainAxisAlignment: MainAxisAlignment.end,
              children: [
                TextButton(
                  onPressed: _saving ? null : () => Navigator.pop(context),
                  child: const Text('Отмена'),
                ),
                const SizedBox(width: 8),
                FilledButton(
                  key: const ValueKey('payments-reminder-save'),
                  onPressed: _saving ? null : _save,
                  child: _saving
                      ? const SizedBox.square(
                          dimension: 20,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Text('Сохранить'),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _save() async {
    final provider = context.read<DataProvider>();
    final entry = widget.entry;
    final days = List<int>.unmodifiable(_days);
    setState(() => _saving = true);
    try {
      if (entry.subscription != null) {
        await provider.updateSubscription(
          entry.subscription!.copyWith(reminderDays: days),
        );
        if (days.isNotEmpty) {
          await provider.requestSubscriptionNotificationPermission();
        }
      } else {
        await provider.updatePlannedPayment(
          entry.payment!.copyWith(reminderDays: days),
        );
        if (days.isNotEmpty) {
          await provider.requestPaymentNotificationPermission();
        }
      }
      if (mounted) Navigator.pop(context);
    } catch (error) {
      if (!mounted) return;
      setState(() => _saving = false);
      ScaffoldMessenger.of(
        context,
      ).showSnackBar(SnackBar(content: Text('Не удалось сохранить: $error')));
    }
  }
}
