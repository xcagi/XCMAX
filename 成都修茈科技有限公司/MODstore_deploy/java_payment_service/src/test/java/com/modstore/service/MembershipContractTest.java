package com.modstore.service;

import com.modstore.model.Order;
import com.modstore.model.PlanTemplate;
import com.modstore.model.Transaction;
import com.modstore.model.User;
import com.modstore.model.UserPlan;
import com.modstore.model.Wallet;
import com.modstore.repository.TransactionRepository;
import com.modstore.repository.UserPlanRepository;
import com.modstore.repository.WalletHoldRepository;
import com.modstore.repository.WalletRepository;
import org.junit.jupiter.api.Test;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.inOrder;
import static org.mockito.Mockito.when;

/** Synthetic repository tests. PostgreSQL locking/provider settlement remain integration gates. */
class MembershipContractTest {
    private static Map<String, Object> terms(int level, long price) {
        return Map.of("version", MembershipContract.VERSION, "approved", true,
                "approval_ref", "synthetic-approval", "level", level,
                "monthly_price_cents", price, "period_days", 30, "allowance_multiplier", 2);
    }

    private static PlanTemplate template(String id, int level, long price) {
        PlanTemplate plan = new PlanTemplate();
        plan.setId(id); plan.setName("Synthetic approved terms"); plan.setPrice(BigDecimal.valueOf(price, 2));
        plan.setMembershipContractJson(MembershipContract.encode(terms(level, price)));
        return plan;
    }

    @Test
    void unapprovedMetadataFailsClosedAndLegacyStaysUnversioned() {
        assertThat(MembershipContract.parse("")).isNull();
        assertThat(MembershipContract.parse(null)).isNull();
        for (Map<String, Object> invalid : List.of(
                Map.<String, Object>of("approved", false), Map.<String, Object>of("level", true),
                Map.<String, Object>of("period_days", 31), Map.<String, Object>of("monthly_price_cents", 19.5),
                Map.<String, Object>of("approval_ref", ""))) {
            Map<String, Object> input = new LinkedHashMap<>(terms(2, 1900)); input.putAll(invalid);
            assertThatThrownBy(() -> MembershipContract.parse(MembershipContract.encode(input)))
                    .isInstanceOf(IllegalArgumentException.class);
        }
    }

    @Test
    void quoteLocksFullPriceAndUpgradeDifferenceWithoutInventingPrepaidProration() {
        LedgerFixture f = new LedgerFixture();
        PlanTemplate higher = template("test_l3", 3, 4900);
        Map<String, Object> upgrade = MembershipContract.quote(f.user, higher, f.periods, f.now);
        assertThat(upgrade.get("action")).isEqualTo("upgrade");
        assertThat(MembershipContract.integer(upgrade, "charged_cents")).isEqualTo(3000);
        assertThat(MembershipContract.integer(upgrade, "monthly_price_cents")).isEqualTo(4900);
        assertThat(upgrade.get("previous_order_id")).isEqualTo("first");
        assertThat(MembershipContract.quote(f.user, f.plan, f.periods, f.now).get("action")).isEqualTo("renew");
        UserPlan future = new UserPlan(); future.setUser(f.user); future.setPlan(f.plan);
        future.setSourceOrderId("renew"); future.setMembershipContractJson(f.period.getMembershipContractJson());
        future.setStartedAt(f.now.plusDays(29)); future.setExpiresAt(f.now.plusDays(59));
        f.periods.add(future);
        assertThatThrownBy(() -> MembershipContract.quote(f.user, higher, f.periods, f.now))
                .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("prepaid");
        f.periods.clear(); f.period.setMembershipContractJson(""); f.periods.add(f.period);
        assertThatThrownBy(() -> MembershipContract.quote(f.user, higher, f.periods, f.now))
                .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("legacy");
    }

    @Test
    void walletUsesCycleFirstAndReplayAndReleasePreserveOriginalSources() {
        LedgerFixture f = new LedgerFixture();
        assertThat(f.service.getAiCreditBalances(f.user).get("membership")).isEqualByComparingTo("38");
        assertThat(f.wallet.getBalance()).isEqualByComparingTo("100");
        f.service.debit(f.user, new BigDecimal("43"), "ai_preauth", "test", "request", "hold", null, "debit");
        f.service.debit(f.user, new BigDecimal("43"), "ai_preauth", "test", "request", "hold", null, "debit");
        assertThat(f.wallet.getBalance()).isEqualByComparingTo("95");
        f.service.credit(f.user, new BigDecimal("8"), "ai_release", "test", "request", "hold", null, "release");
        f.service.credit(f.user, new BigDecimal("8"), "ai_release", "test", "request", "hold", null, "release");
        assertThat(f.wallet.getBalance()).isEqualByComparingTo("100");
        assertThat(f.service.getAiCreditBalances(f.user).get("membership")).isEqualByComparingTo("3");
        assertThat(f.rows.values().stream().filter(row -> "membership_allowance".equals(row.getTransactionType())).count()).isEqualTo(1);
        assertThatThrownBy(() -> f.service.debit(f.user, new BigDecimal("44"), "ai_preauth", "test", "request", "hold", null, "debit"))
                .isInstanceOf(IllegalStateException.class);
    }

    @Test
    void expiryAndRefundCannotConvertHeldAllowanceIntoCash() {
        for (boolean refund : List.of(false, true)) {
            LedgerFixture f = new LedgerFixture();
            f.service.debit(f.user, new BigDecimal("40"), "ai_preauth", "test", "request", "hold", null, "debit");
            if (refund) {
                f.period.setActive(false);
                Order order = new Order(); order.setUser(f.user); order.setOutTradeNo("first"); order.setOrderKind("plan");
                order.setPlanId(f.plan.getId()); order.setMembershipContractJson(f.period.getMembershipContractJson());
                f.service.revokePlanMembershipTokenAllowance(order);
            } else {
                f.period.setExpiresAt(f.now.minusSeconds(1));
                f.rows.values().stream().filter(row -> "membership_allowance".equals(row.getTransactionType()))
                        .forEach(row -> row.setExpiresAt(f.now.minusSeconds(1)));
            }
            f.service.credit(f.user, new BigDecimal("40"), "ai_release", "test", "request", "hold", null, "release");
            assertThat(f.wallet.getBalance()).isEqualByComparingTo("100");
            assertThat(f.service.getAiCreditBalances(f.user).get("membership")).isEqualByComparingTo("0");
        }
    }

    @Test
    void originalCreditAndCycleBalanceBothLockOwnerBeforeWallet() {
        LedgerFixture f = new LedgerFixture();
        f.service.credit(f.user, new BigDecimal("50"), "admin_credit", "test", null, null, null, "credit");
        f.service.getAiCreditBalances(f.user);
        var order = inOrder(f.wallets);
        order.verify(f.wallets).lockOwner(f.user.getId());
        order.verify(f.wallets).findByUserIdForUpdate(f.user.getId());
        order.verify(f.wallets).lockOwner(f.user.getId());
        order.verify(f.wallets).findByUserIdForUpdate(f.user.getId());
        assertThat(f.wallet.getBalance()).isEqualByComparingTo("150");
    }

    @Test
    void futurePeriodDoesNotGrantBeforeItStartsOrRewriteLockedPrice() {
        LedgerFixture f = new LedgerFixture();
        f.period.setStartedAt(f.now.plusDays(1)); f.period.setExpiresAt(f.now.plusDays(31));
        assertThat(f.service.getAiCreditBalances(f.user).get("membership")).isEqualByComparingTo("0");
        f.period.setStartedAt(f.now.minusSeconds(1));
        f.plan.setPrice(new BigDecimal("999"));
        f.plan.setMembershipContractJson(MembershipContract.encode(terms(2, 99900)));
        assertThat(f.service.getAiCreditBalances(f.user).get("membership")).isEqualByComparingTo("38");
        assertThat(f.wallet.getBalance()).isEqualByComparingTo("100");
    }

    private static final class LedgerFixture {
        final LocalDateTime now = LocalDateTime.now(ZoneOffset.UTC);
        final User user = new User();
        final PlanTemplate plan = template("test_l2", 2, 1900);
        final UserPlan period = new UserPlan();
        final List<UserPlan> periods = new ArrayList<>();
        final Map<Long, Transaction> rows = new LinkedHashMap<>();
        final Wallet wallet = new Wallet();
        final WalletRepository wallets = mock(WalletRepository.class);
        final WalletService service;
        LedgerFixture() {
            user.setId(991L); user.setUsername("synthetic");
            wallet.setUser(user); wallet.setId(1L); wallet.setBalance(new BigDecimal("100"));
            Map<String, Object> snapshot = MembershipContract.quote(user, plan, List.of(), now);
            period.setId(1L); period.setUser(user); period.setPlan(plan); period.setSourceOrderId("first");
            period.setMembershipContractJson(MembershipContract.encode(snapshot));
            period.setStartedAt(now.minusSeconds(1)); period.setExpiresAt(now.plusDays(30)); periods.add(period);
            TransactionRepository transactions = mock(TransactionRepository.class);
            UserPlanRepository userPlans = mock(UserPlanRepository.class);
            when(wallets.findByUser(user)).thenReturn(Optional.of(wallet));
            when(wallets.findByUserIdForUpdate(user.getId())).thenReturn(Optional.of(wallet));
            when(wallets.save(any(Wallet.class))).thenAnswer(call -> call.getArgument(0));
            when(userPlans.findByUserAndActiveTrue(user)).thenAnswer(call -> periods.stream().filter(UserPlan::isActive).toList());
            when(transactions.findByIdempotencyKey(anyString())).thenAnswer(call -> rows.values().stream()
                    .filter(row -> call.getArgument(0).equals(row.getIdempotencyKey())).findFirst());
            when(transactions.findById(anyLong())).thenAnswer(call -> Optional.ofNullable(rows.get(call.getArgument(0))));
            when(transactions.findByUserAndTransactionTypeOrderByExpiresAtAscIdAsc(user, "membership_allowance"))
                    .thenAnswer(call -> rows.values().stream().filter(row -> "membership_allowance".equals(row.getTransactionType())).toList());
            when(transactions.findByUserAndOrderNoOrderByCreatedAtDesc(any(User.class), anyString()))
                    .thenAnswer(call -> rows.values().stream().filter(row -> call.getArgument(1).equals(row.getOrderNo())).toList());
            when(transactions.save(any(Transaction.class))).thenAnswer(call -> save(call.getArgument(0)));
            when(transactions.saveAndFlush(any(Transaction.class))).thenAnswer(call -> save(call.getArgument(0)));
            service = new WalletService(wallets, transactions, mock(WalletHoldRepository.class), userPlans, mock(AccountLevelService.class));
        }
        Transaction save(Transaction row) {
            if (row.getId() == null) row.setId((long) rows.size() + 1);
            rows.put(row.getId(), row); return row;
        }
    }
}
