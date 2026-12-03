import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import '../providers/data_provider.dart';
import '../services/payment_calendar.dart';
import '../theme/cashflow_theme.dart';
import '../utils/cashflow_formatters.dart';
import 'planned_payments_screen.dart';

/// Kind colours differ in lightness as well as hue; labels accompany them.
const paymentKindColors = {
  PaymentsSection.subscriptions: CashFlowTheme.blue,
  PaymentsSection.recurring: Color(0xFFB96800),
  PaymentsSection.oneOff: CashFlowTheme.navy,
};

/// Day fills from the lightest (level 1) to the darkest (level 4).
const paymentHeatColors = [
  Color(0xFFE8F1FF),
  Color(0xFFA9C7FF),
  Color(0xFF5D93EA),
  Color(0xFF102C54),
];

const _kindTitles = {
  PaymentsSection.subscriptions: 'Подписки',
  PaymentsSection.recurring: 'Регулярные',
  PaymentsSection.oneOff: 'Разовые',
};

/// «Календарь» mode of «Платежи»: a month heat map with sums per day and
/// kind, which can be collapsed to one line, and the next seven days.
class PaymentsCalendarView extends StatefulWidget {
  const PaymentsCalendarView({
    super.key,
    required this.collapsed,
    required this.onCollapsedChanged,
    required this.onOpen,
  });

  final bool collapsed;
  final ValueChanged<bool> onCollapsedChanged;
  final ValueChanged<PaymentOccurrence> onOpen;

  @override
  State<PaymentsCalendarView> createState() => _PaymentsCalendarViewState();
}

class _PaymentsCalendarViewState extends State<PaymentsCalendarView> {
  DateTime? _month;

  @override
  Widget build(BuildContext context) => Consumer<DataProvider>(
        builder: (context, provider, _) {
          final today = provider.businessToday;
          final shown = _month ?? DateTime(today.year, today.month);
          final month = PaymentCalendarMonth.build(
            month: shown,
            subscriptions: provider.subscriptions,
            payments: provider.plannedPayments,
            today: today,
          );
          final upcoming = upcomingPayments(
            subscriptions: provider.subscriptions,
            payments: provider.plannedPayments,
            today: today,
          );
          final card = _MonthCard(
            month: month,
            today: today,
            collapsed: widget.collapsed,
            onCollapsedChanged: widget.onCollapsedChanged,
            onMonth: (delta) => setState(
              () => _month = DateTime(shown.year, shown.month + delta),
            ),
            onDay: (day) => _showDay(context, month, day),
          );
          final upcomingList = _UpcomingList(
            items: upcoming,
            today: today,
            onOpen: widget.onOpen,
          );
          Future<void> refresh() => Future.wait([
                provider.fetchSubscriptions(),
                provider.fetchPlannedPayments(),
              ]);
          return LayoutBuilder(builder: (context, constraints) {
            if (constraints.maxWidth >= 840) {
              return Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  SizedBox(
                    width: 460,
                    child: RefreshIndicator(
                      onRefresh: refresh,
                      child: ListView(
                        padding: const EdgeInsets.all(16),
                        children: [card],
                      ),
                    ),
                  ),
                  const VerticalDivider(width: 1),
                  Expanded(
                    child: ListView(
                      padding: const EdgeInsets.all(16),
                      children: [upcomingList],
                    ),
                  ),
                ],
              );
            }
            return Align(
              alignment: Alignment.topCenter,
              child: ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 720),
                child: RefreshIndicator(
                  onRefresh: refresh,
                  child: ListView(
                    physics: const AlwaysScrollableScrollPhysics(),
                    padding: const EdgeInsets.fromLTRB(8, 8, 8, 24),
                    children: [
                      card,
                      const SizedBox(height: 12),
                      upcomingList,
                    ],
                  ),
                ),
              ),
            );
          });
        },
      );

  Future<void> _showDay(
    BuildContext context,
    PaymentCalendarMonth month,
    int day,
  ) async {
    final items = month.on(day);
    if (items.isEmpty) return;
    final date = DateTime(month.month.year, month.month.month, day);
    final today = context.read<DataProvider>().businessToday;
    final chosen = await showModalBottomSheet<PaymentOccurrence>(
      context: context,
      showDragHandle: true,
      constraints: const BoxConstraints(maxWidth: 560),
      builder: (context) => SafeArea(
        child: SingleChildScrollView(
          key: const ValueKey('payments-day-sheet'),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(24, 0, 24, 8),
                child: Text(
                  dayMonthLabel(date),
                  style: Theme.of(context).textTheme.titleLarge,
                ),
              ),
              for (final item in items)
                ListTile(
                  key: ValueKey(
                    'payments-day-item-${item.section.name}-${item.id}',
                  ),
                  leading: Icon(
                    item.paid ? Icons.check_circle : Icons.circle,
                    color: paymentKindColors[item.section],
                  ),
                  title: Text(item.name),
                  subtitle: Text(
                    '${paymentKindLabel(item.section)} · '
                    '${paymentReminderState(item, today)}',
                    style: item.overdue
                        ? TextStyle(color: Theme.of(context).colorScheme.error)
                        : null,
                  ),
                  trailing: Text(
                    paymentMoneyLabel(item.amount, item.currency),
                    style: const TextStyle(fontWeight: FontWeight.w700),
                  ),
                  onTap: () => Navigator.pop(context, item),
                ),
              const SizedBox(height: 8),
            ],
          ),
        ),
      ),
    );
    if (chosen != null && mounted) widget.onOpen(chosen);
  }
}

class _MonthCard extends StatelessWidget {
  const _MonthCard({
    required this.month,
    required this.today,
    required this.collapsed,
    required this.onCollapsedChanged,
    required this.onMonth,
    required this.onDay,
  });

  final PaymentCalendarMonth month;
  final DateTime today;
  final bool collapsed;
  final ValueChanged<bool> onCollapsedChanged;
  final ValueChanged<int> onMonth;
  final ValueChanged<int> onDay;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final title = CashFlowFormatters.month(month.month);
    final total = Text(
      paymentMoneyLabel(month.total, month.currency),
      key: const ValueKey('payments-calendar-total'),
      maxLines: 1,
      style: theme.textTheme.titleLarge?.copyWith(
        fontWeight: FontWeight.w800,
        color: CashFlowTheme.navy,
      ),
    );
    final toggle = IconButton(
      key: const ValueKey('payments-calendar-collapse'),
      tooltip: collapsed ? 'Показать календарь' : 'Скрыть календарь',
      constraints: const BoxConstraints.tightFor(width: 44, height: 44),
      padding: EdgeInsets.zero,
      onPressed: () => onCollapsedChanged(!collapsed),
      icon: Icon(collapsed ? Icons.expand_more : Icons.expand_less),
    );
    final titleStyle = theme.textTheme.titleMedium?.copyWith(
      fontWeight: FontWeight.w700,
      color: CashFlowTheme.navy,
    );
    return Card(
      key: const ValueKey('payments-calendar-card'),
      margin: EdgeInsets.zero,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(10, 6, 6, 10),
        child: collapsed
            ? Row(
                children: [
                  const SizedBox(width: 4),
                  Flexible(
                    child: Text(
                      title,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: titleStyle,
                    ),
                  ),
                  const SizedBox(width: 10),
                  Expanded(child: _KindBar(month: month)),
                  const SizedBox(width: 10),
                  FittedBox(fit: BoxFit.scaleDown, child: total),
                  toggle,
                ],
              )
            : Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(
                    children: [
                      _NavButton(
                        key: const ValueKey('payments-calendar-prev'),
                        icon: Icons.chevron_left,
                        tooltip: 'Предыдущий месяц',
                        onPressed: () => onMonth(-1),
                      ),
                      // Title and total share the width left by the buttons
                      // and shrink to fit rather than overflow on phones.
                      Flexible(
                        flex: 5,
                        child: FittedBox(
                          fit: BoxFit.scaleDown,
                          child: Text(
                            title,
                            key: const ValueKey('payments-calendar-month'),
                            maxLines: 1,
                            style: titleStyle,
                          ),
                        ),
                      ),
                      _NavButton(
                        key: const ValueKey('payments-calendar-next'),
                        icon: Icons.chevron_right,
                        tooltip: 'Следующий месяц',
                        onPressed: () => onMonth(1),
                      ),
                      Expanded(
                        flex: 4,
                        child: Align(
                          alignment: Alignment.centerRight,
                          child: FittedBox(
                            fit: BoxFit.scaleDown,
                            child: total,
                          ),
                        ),
                      ),
                      toggle,
                    ],
                  ),
                  Padding(
                    padding: const EdgeInsets.fromLTRB(2, 4, 4, 0),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        _KindBar(month: month),
                        const SizedBox(height: 8),
                        _KindLegend(month: month),
                        const SizedBox(height: 10),
                        _MonthGrid(month: month, today: today, onDay: onDay),
                        const SizedBox(height: 8),
                        const _HeatLegend(),
                        if (month.otherCurrencies.isNotEmpty) ...[
                          const SizedBox(height: 6),
                          Text(
                            'Не входят в сумму: ${month.otherCurrencies.entries.map((e) => paymentMoneyLabel(e.value, e.key)).join(' + ')}',
                            style: theme.textTheme.bodySmall,
                          ),
                        ],
                      ],
                    ),
                  ),
                ],
              ),
      ),
    );
  }
}

class _NavButton extends StatelessWidget {
  const _NavButton({
    super.key,
    required this.icon,
    required this.tooltip,
    required this.onPressed,
  });

  final IconData icon;
  final String tooltip;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => IconButton(
        tooltip: tooltip,
        constraints: const BoxConstraints.tightFor(width: 44, height: 44),
        padding: EdgeInsets.zero,
        onPressed: onPressed,
        icon: Icon(icon),
      );
}

class _KindBar extends StatelessWidget {
  const _KindBar({required this.month});

  final PaymentCalendarMonth month;

  @override
  Widget build(BuildContext context) {
    final parts = [
      for (final section in PaymentsSection.values)
        if (month.kindTotals[section]! > 0) section,
    ];
    final label = PaymentsSection.values
        .map((s) =>
            '${_kindTitles[s]} ${paymentMoneyLabel(month.kindTotals[s]!, month.currency)}')
        .join(', ');
    return Semantics(
      label: label,
      child: ClipRRect(
        key: const ValueKey('payments-kind-bar'),
        borderRadius: BorderRadius.circular(4),
        child: SizedBox(
          height: 8,
          child: parts.isEmpty
              ? ColoredBox(
                  color: Theme.of(context).colorScheme.surfaceContainerHighest,
                )
              : Row(
                  children: [
                    for (final (index, section) in parts.indexed) ...[
                      if (index > 0) const SizedBox(width: 2),
                      Expanded(
                        flex: (month.kindTotals[section]! * 100).round().clamp(
                              1,
                              1 << 30,
                            ),
                        child: ColoredBox(color: paymentKindColors[section]!),
                      ),
                    ],
                  ],
                ),
        ),
      ),
    );
  }
}

class _KindLegend extends StatelessWidget {
  const _KindLegend({required this.month});

  final PaymentCalendarMonth month;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Row(
      children: [
        for (final section in PaymentsSection.values)
          Expanded(
            child: Column(
              key: ValueKey('payments-kind-total-${section.name}'),
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Container(
                      width: 8,
                      height: 8,
                      decoration: BoxDecoration(
                        color: paymentKindColors[section],
                        borderRadius: BorderRadius.circular(2),
                      ),
                    ),
                    const SizedBox(width: 4),
                    Flexible(
                      child: Text(
                        _kindTitles[section]!,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.labelSmall?.copyWith(
                          color: theme.colorScheme.onSurfaceVariant,
                        ),
                      ),
                    ),
                  ],
                ),
                FittedBox(
                  fit: BoxFit.scaleDown,
                  child: Text(
                    paymentMoneyLabel(
                      month.kindTotals[section]!,
                      month.currency,
                    ),
                    style: theme.textTheme.labelLarge?.copyWith(
                      fontWeight: FontWeight.w700,
                    ),
                  ),
                ),
              ],
            ),
          ),
      ],
    );
  }
}

class _MonthGrid extends StatelessWidget {
  const _MonthGrid({
    required this.month,
    required this.today,
    required this.onDay,
  });

  final PaymentCalendarMonth month;
  final DateTime today;
  final ValueChanged<int> onDay;

  static const _weekdays = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final leading = month.month.weekday - 1;
    final cells = <int?>[
      for (var i = 0; i < leading; i++) null,
      for (var day = 1; day <= month.daysInMonth; day++) day,
    ];
    while (cells.length % 7 != 0) {
      cells.add(null);
    }
    return Column(
      children: [
        Row(
          children: [
            for (final name in _weekdays)
              Expanded(
                child: Text(
                  name,
                  textAlign: TextAlign.center,
                  style: theme.textTheme.labelSmall?.copyWith(
                    color: theme.colorScheme.onSurfaceVariant,
                  ),
                ),
              ),
          ],
        ),
        const SizedBox(height: 4),
        for (var row = 0; row < cells.length ~/ 7; row++)
          Row(
            children: [
              for (final day in cells.skip(row * 7).take(7))
                Expanded(
                  child: Padding(
                    padding: const EdgeInsets.all(1.5),
                    child: day == null
                        ? const SizedBox(height: 46)
                        : _DayCell(
                            date: DateTime(
                              month.month.year,
                              month.month.month,
                              day,
                            ),
                            sum: month.daySums[day] ?? 0,
                            hasItems: month.on(day).isNotEmpty,
                            overdue: month.overdueDays.contains(day),
                            today: today,
                            onTap: () => onDay(day),
                          ),
                  ),
                ),
            ],
          ),
      ],
    );
  }
}

class _DayCell extends StatelessWidget {
  const _DayCell({
    required this.date,
    required this.sum,
    required this.hasItems,
    required this.overdue,
    required this.today,
    required this.onTap,
  });

  final DateTime date;
  final double sum;
  final bool hasItems;
  final bool overdue;
  final DateTime today;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final level = paymentHeatLevel(sum);
    final isToday = date == today;
    final past = date.isBefore(today) && !overdue;
    final fill = level == 0 ? scheme.surface : paymentHeatColors[level - 1];
    final ink = level >= 3 ? Colors.white : scheme.onSurface;
    final border = isToday
        ? BorderSide(color: CashFlowTheme.blue, width: 2)
        : overdue
            ? BorderSide(color: scheme.error, width: 2)
            : BorderSide(color: scheme.outlineVariant);
    return Semantics(
      button: hasItems,
      label: [
        dayMonthLabel(date),
        if (sum > 0) paymentMoneyLabel(sum, 'RUB'),
        if (overdue) 'просрочено',
        if (isToday) 'сегодня',
      ].join(', '),
      excludeSemantics: true,
      child: Opacity(
        opacity: past ? 0.55 : 1,
        child: Material(
          key: ValueKey('payments-calendar-day-${date.day}'),
          color: fill,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(8),
            side: border,
          ),
          clipBehavior: Clip.antiAlias,
          child: InkWell(
            onTap: hasItems ? onTap : null,
            child: SizedBox(
              height: 46,
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Text(
                    '${date.day}',
                    style: TextStyle(
                      fontSize: 12,
                      fontWeight: isToday ? FontWeight.w800 : FontWeight.w500,
                      color: ink,
                    ),
                  ),
                  if (sum > 0)
                    FittedBox(
                      fit: BoxFit.scaleDown,
                      child: Text(
                        shortPaymentAmount(sum),
                        key: ValueKey('payments-calendar-sum-${date.day}'),
                        style: TextStyle(
                          fontSize: 10,
                          fontWeight: FontWeight.w700,
                          color: ink,
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _HeatLegend extends StatelessWidget {
  const _HeatLegend();

  @override
  Widget build(BuildContext context) {
    final style = Theme.of(context).textTheme.labelSmall?.copyWith(
          color: Theme.of(context).colorScheme.onSurfaceVariant,
        );
    return Row(
      mainAxisAlignment: MainAxisAlignment.end,
      children: [
        Text('меньше', style: style),
        for (final color in paymentHeatColors)
          Container(
            width: 14,
            height: 10,
            margin: const EdgeInsets.only(left: 4),
            decoration: BoxDecoration(
              color: color,
              borderRadius: BorderRadius.circular(3),
            ),
          ),
        const SizedBox(width: 4),
        Text('больше', style: style),
      ],
    );
  }
}

class _UpcomingList extends StatelessWidget {
  const _UpcomingList({
    required this.items,
    required this.today,
    required this.onOpen,
  });

  final List<PaymentOccurrence> items;
  final DateTime today;
  final ValueChanged<PaymentOccurrence> onOpen;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final totals = <String, double>{};
    for (final item in items) {
      totals.update(item.currency, (v) => v + item.amount,
          ifAbsent: () => item.amount);
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(4, 0, 4, 8),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.baseline,
            textBaseline: TextBaseline.alphabetic,
            children: [
              Expanded(
                child: Text(
                  'Ближайшие 7 дней',
                  style: theme.textTheme.titleSmall?.copyWith(
                    fontWeight: FontWeight.w700,
                    color: CashFlowTheme.navy,
                  ),
                ),
              ),
              if (items.isNotEmpty)
                Text(
                  '${totals.entries.map((e) => paymentMoneyLabel(e.value, e.key)).join(' + ')}'
                  ' · ${paymentCountLabel(items.length)}',
                  key: const ValueKey('payments-upcoming-summary'),
                  style: theme.textTheme.bodySmall?.copyWith(
                    color: theme.colorScheme.onSurfaceVariant,
                  ),
                ),
            ],
          ),
        ),
        Card(
          margin: EdgeInsets.zero,
          clipBehavior: Clip.antiAlias,
          child: items.isEmpty
              ? Padding(
                  padding: const EdgeInsets.all(16),
                  child: Text(
                    'В ближайшие 7 дней платежей нет',
                    key: const ValueKey('payments-upcoming-empty'),
                    style: theme.textTheme.bodyMedium?.copyWith(
                      color: theme.colorScheme.onSurfaceVariant,
                    ),
                  ),
                )
              : Column(
                  children: [
                    for (final (index, item) in items.indexed) ...[
                      if (index > 0) const Divider(height: 1),
                      _UpcomingRow(
                        item: item,
                        today: today,
                        onTap: () => onOpen(item),
                      ),
                    ],
                  ],
                ),
        ),
      ],
    );
  }
}

class _UpcomingRow extends StatelessWidget {
  const _UpcomingRow({
    required this.item,
    required this.today,
    required this.onTap,
  });

  final PaymentOccurrence item;
  final DateTime today;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final isToday = item.date == today;
    return InkWell(
      key: ValueKey(
        'payments-upcoming-${item.section.name}-${item.id}-'
        '${item.date.month}-${item.date.day}',
      ),
      onTap: onTap,
      child: ConstrainedBox(
        constraints: const BoxConstraints(minHeight: 52),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          child: Row(
            children: [
              SizedBox(
                width: 62,
                child: Text(
                  isToday ? 'Сегодня' : shortDayMonthLabel(item.date),
                  style: TextStyle(
                    fontSize: 12,
                    fontWeight: FontWeight.w700,
                    color: item.overdue
                        ? scheme.error
                        : isToday
                            ? CashFlowTheme.blue
                            : scheme.onSurfaceVariant,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      item.name,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: theme.textTheme.bodyLarge?.copyWith(
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                    Text(
                      '${paymentKindLabel(item.section)} · '
                      '${paymentReminderState(item, today)}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: theme.textTheme.bodySmall?.copyWith(
                        color: scheme.onSurfaceVariant,
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 8),
              Text(
                paymentMoneyLabel(item.amount, item.currency),
                style: theme.textTheme.bodyLarge?.copyWith(
                  fontWeight: FontWeight.w700,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
