package com.modstore.service;

import com.modstore.event.EventContracts;
import com.modstore.model.*;
import com.modstore.repository.*;
import com.modstore.util.MoneyUtils;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.*;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.data.domain.Pageable;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.SimpleTransactionStatus;
import org.springframework.transaction.PlatformTransactionManager;

import java.math.BigDecimal;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.*;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.lenient;
import static org.mockito.Mockito.*;

@ExtendWith(MockitoExtension.class)
class OrderServiceTest {

    @Mock OrderRepository orderRepository;
    @Mock TransactionRepository transactionRepository;
    @Mock UserRepository userRepository;
    @Mock WalletService walletService;
    @Mock EntitlementService entitlementService;
    @Mock PlanTemplateRepository planTemplateRepository;
    @Mock CatalogItemRepository catalogItemRepository;
    @Mock WebhookDispatcher webhookDispatcher;
    @Mock AssetInstallCommandService assetInstallCommandService;
    @Mock AccountLevelService accountLevelService;
    @Mock AlipayService alipayService;
    @Mock WechatPayService wechatPayService;
    @Mock PlatformTransactionManager transactionManager;

    @InjectMocks OrderService orderService;

    private User user;

    @BeforeEach
    void setUp() {
        user = new User();
        user.setId(1L);
        user.setUsername("testuser");
        user.setPasswordHash("hash");
        lenient().when(transactionManager.getTransaction(any(TransactionDefinition.class)))
                .thenReturn(new SimpleTransactionStatus(true));
    }

    @Test
    void updateOrderStatusHandlesMissingIdempotentAndCompleteProviderUpdates() {
        when(orderRepository.findByOutTradeNoForUpdate("missing")).thenReturn(Optional.empty());
        orderService.updateOrderStatus("missing", "failed", null, null, null);

        Order pending = buildPendingOrder("OT-STATUS", "plan", new BigDecimal("19.90"));
        LocalDateTime paidAt = LocalDateTime.now();
        when(orderRepository.findByOutTradeNoForUpdate("OT-STATUS"))
                .thenReturn(Optional.of(pending));
        orderService.updateOrderStatus("OT-STATUS", "paid", "TRADE-1", "BUYER-1", paidAt);

        assertThat(pending.getStatus()).isEqualTo("paid");
        assertThat(pending.getTradeNo()).isEqualTo("TRADE-1");
        assertThat(pending.getBuyerId()).isEqualTo("BUYER-1");
        assertThat(pending.getPaidAt()).isEqualTo(paidAt);
        verify(orderRepository).save(pending);

        orderService.updateOrderStatus("OT-STATUS", "paid", null, null, null);
        verify(orderRepository, times(1)).save(pending);
    }

    private Order buildPendingOrder(String outTradeNo, String kind, BigDecimal amount) {
        Order order = new Order();
        order.setOutTradeNo(outTradeNo);
        order.setUser(user);
        order.setSubject("test");
        order.setTotalAmount(amount);
        order.setOrderKind(kind);
        order.setStatus("pending");
        order.setFulfilled(false);
        return order;
    }

    private Order buildPaidOrder(String outTradeNo, String kind, BigDecimal amount) {
        Order order = buildPendingOrder(outTradeNo, kind, amount);
        order.setStatus("paid");
        order.setPaidAt(LocalDateTime.now());
        return order;
    }

    @Test
    void customerValueFulfillmentEvidenceDelegatesForFulfilledCatalogAndPlanOrders() {
        Order order = buildPaidOrder("OT-VALUE", "item", new BigDecimal("9.90"));
        order.setItemId(42L);
        order.setFulfilled(true);
        when(entitlementService.catalogFulfillmentEvidence("OT-VALUE", 42L))
                .thenReturn(Map.of("verified", true, "artifact_id", "catalog:pack@1.0.0"));

        Map<String, Object> result = orderService.getCustomerValueFulfillmentEvidence(order);

        assertThat(result.get("verified")).isEqualTo(true);
        verify(entitlementService).catalogFulfillmentEvidence("OT-VALUE", 42L);

        Order planOrder = buildPaidOrder("OT-PLAN-VALUE", "plan", new BigDecimal("19.90"));
        planOrder.setPlanId("pro");
        planOrder.setFulfilled(true);
        when(entitlementService.planFulfillmentEvidence("OT-PLAN-VALUE", "pro"))
                .thenReturn(Map.of("verified", true, "artifact_id", "service-plan:pro@abc"));

        assertThat(orderService.getCustomerValueFulfillmentEvidence(planOrder).get("verified"))
                .isEqualTo(true);
        verify(entitlementService).planFulfillmentEvidence("OT-PLAN-VALUE", "pro");

        order.setFulfilled(false);
        assertThat(orderService.getCustomerValueFulfillmentEvidence(order).get("reason"))
                .isEqualTo("order_not_fulfilled");
    }

    @Nested
    class CreateOrder {
        @Test
        void createsOrderWithCorrectFields() {
            Order saved = buildPendingOrder("OT-1", "item", new BigDecimal("9.90"));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            Order result = orderService.createOrder(user, "OT-1", "test", new BigDecimal("9.90"),
                    "item", 10L, null, "req-1");

            assertThat(result.getOutTradeNo()).isEqualTo("OT-1");
            assertThat(result.getOrderKind()).isEqualTo("item");
            assertThat(result.getStatus()).isEqualTo("pending");
            assertThat(result.isFulfilled()).isFalse();
            assertThat(result.getRequestId()).isEqualTo("req-1");
            assertThat(user.getAccountState()).isEqualTo("pending_plan");
            verify(userRepository, never()).save(any());
        }

        @Test
        void snapshotsOnlyFullyVerifiedEnterpriseIdentity() {
            LocalDateTime verifiedAt = LocalDateTime.of(2026, 9, 4, 9, 0);
            user.setEnterprise(true);
            user.setEnterpriseSubjectId("credit-code-001");
            user.setEnterpriseLegalName("真实客户甲有限公司");
            user.setEnterpriseVerificationSha256("a".repeat(64));
            user.setEnterpriseVerifiedAt(verifiedAt);
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            Order result = orderService.createOrder(
                    user, "OT-IDENTITY", "test", new BigDecimal("99.00"),
                    "plan", null, "plan_enterprise", "req-identity"
            );

            assertThat(result.getEnterpriseSubjectId()).isEqualTo("credit-code-001");
            assertThat(result.getEnterpriseLegalName()).isEqualTo("真实客户甲有限公司");
            assertThat(result.getEnterpriseVerificationSha256()).isEqualTo("a".repeat(64));
            assertThat(result.getEnterpriseVerifiedAt()).isEqualTo(verifiedAt);

            user.setEnterpriseVerificationSha256("not-a-digest");
            Order unverified = orderService.createOrder(
                    user, "OT-UNVERIFIED", "test", new BigDecimal("99.00"),
                    "plan", null, "plan_enterprise", "req-unverified"
            );
            assertThat(unverified.getEnterpriseSubjectId()).isNull();
        }

        @Test
        void accountLicenseOrderMovesUnlicensedAccountToPendingPayment() {
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            orderService.createOrder(user, "OT-LICENSE", "30 天试用", new BigDecimal("99.00"),
                    "plan", null, "saas-trial-30", "req-license");

            assertThat(user.getAccountState()).isEqualTo("pending_payment");
            verify(userRepository).save(user);
        }

        @Test
        void membershipOrderDoesNotChangeDesktopAccountState() {
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            orderService.createOrder(user, "OT-MEMBER", "企业版额度", new BigDecimal("999.00"),
                    "plan", null, "plan_enterprise", "req-member");

            assertThat(user.getAccountState()).isEqualTo("pending_plan");
            verify(userRepository, never()).save(any());
        }

        @Test
        void keepsAlreadyActiveAccountActiveWhenCreatingAnotherOrder() {
            user.setAccountState("active");
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            orderService.createOrder(user, "OT-ACTIVE", "test", new BigDecimal("9.90"),
                    "plan", null, "plan_enterprise", "req-active");

            assertThat(user.getAccountState()).isEqualTo("active");
            verify(userRepository, never()).save(any());
        }
    }

    @Nested
    class ResolveCheckoutFields {
        @Test
        void retiredLicensesCannotCreateNewCheckoutEvenWithAnActiveCatalogRow() {
            for (String suffix : List.of("starter", "growth", "max", "ultra")) {
                assertThatThrownBy(() -> orderService.resolveCheckoutFields(
                        Map.of("plan_id", "saas-permanent-" + suffix), user))
                        .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("不再新售");
            }
            verifyNoInteractions(planTemplateRepository);
        }

        @Test
        void buyoutCheckoutUsesServerPriceAndRejectsDuplicatePermanentPurchase() {
            PlanTemplate plan = new PlanTemplate();
            plan.setId(AccountLicensePlans.STANDARD_PLAN_ID);
            plan.setPrice(new BigDecimal("3000.00"));
            plan.setActive(true);
            when(planTemplateRepository.findById(plan.getId())).thenReturn(Optional.of(plan));
            when(entitlementService.quoteMembership(user, plan)).thenReturn(null);
            Map<String, Object> resolved = orderService.resolveCheckoutFields(
                    Map.of("plan_id", plan.getId(), "total_amount", "0.01"), user);
            assertThat((BigDecimal) resolved.get("total_amount")).isEqualByComparingTo("3000.00");

            when(entitlementService.hasPermanentLicense(user)).thenReturn(true);
            for (String planId : List.of(plan.getId(), "saas-trial-30")) {
                assertThatThrownBy(() -> orderService.resolveCheckoutFields(Map.of("plan_id", planId), user))
                        .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("无需重复");
            }
        }

        @Test
        void walletRechargeSetsKindAndAmount() {
            Map<String, Object> req = Map.of("wallet_recharge", true, "total_amount", "50.00");

            Map<String, Object> resolved = orderService.resolveCheckoutFields(req, user);

            assertThat(resolved.get("order_kind")).isEqualTo("wallet");
            assertThat(resolved.get("total_amount")).isEqualTo(new BigDecimal("50.00"));
            assertThat(resolved.get("wallet_recharge")).isEqualTo(true);
        }

        @Test
        void walletRechargeRejectsZeroAmount() {
            Map<String, Object> req = Map.of("wallet_recharge", true, "total_amount", "0");

            assertThatThrownBy(() -> orderService.resolveCheckoutFields(req, user))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("大于 0");
        }

        @Test
        void planIdResolvesToPlanPrice() {
            PlanTemplate plan = new PlanTemplate();
            plan.setId("pro");
            plan.setPrice(new BigDecimal("199.00"));
            plan.setActive(true);
            when(planTemplateRepository.findById("pro")).thenReturn(Optional.of(plan));
            when(entitlementService.quoteMembership(user, plan)).thenReturn(null);

            Map<String, Object> req = Map.of("plan_id", "pro", "wallet_recharge", false);
            Map<String, Object> resolved = orderService.resolveCheckoutFields(req, user);

            assertThat(resolved.get("order_kind")).isEqualTo("plan");
            assertThat(resolved.get("total_amount")).isEqualTo(new BigDecimal("199.00"));
            assertThat(resolved.get("plan_id")).isEqualTo("pro");
        }

        @Test
        void inactivePlanThrows() {
            PlanTemplate plan = new PlanTemplate();
            plan.setId("old");
            plan.setActive(false);
            when(planTemplateRepository.findById("old")).thenReturn(Optional.of(plan));

            Map<String, Object> req = Map.of("plan_id", "old", "wallet_recharge", false);

            assertThatThrownBy(() -> orderService.resolveCheckoutFields(req, user))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("套餐不存在");
        }

        @Test
        void itemIdResolvesToItemPrice() {
            CatalogItem item = new CatalogItem();
            item.setId(42L);
            item.setName("Cool MOD");
            item.setPrice(new BigDecimal("29.90"));
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(item));
            when(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).thenReturn(false);

            Map<String, Object> req = Map.of("item_id", 42, "wallet_recharge", false);
            Map<String, Object> resolved = orderService.resolveCheckoutFields(req, user);

            assertThat(resolved.get("order_kind")).isEqualTo("item");
            assertThat(resolved.get("total_amount")).isEqualTo(new BigDecimal("29.90"));
        }

        @Test
        void alreadyPurchasedItemThrows() {
            CatalogItem item = new CatalogItem();
            item.setId(42L);
            item.setName("Cool MOD");
            item.setPrice(new BigDecimal("29.90"));
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(item));
            when(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).thenReturn(true);

            Map<String, Object> req = Map.of("item_id", 42, "wallet_recharge", false);

            assertThatThrownBy(() -> orderService.resolveCheckoutFields(req, user))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("已购买");
        }

        @Test
        void freeItemThrows() {
            CatalogItem item = new CatalogItem();
            item.setId(42L);
            item.setName("Free MOD");
            item.setPrice(BigDecimal.ZERO);
            when(catalogItemRepository.findById(42L)).thenReturn(Optional.of(item));
            when(entitlementService.hasPurchasedOrActiveEntitlement(user, 42L)).thenReturn(false);

            Map<String, Object> req = Map.of("item_id", 42, "wallet_recharge", false);

            assertThatThrownBy(() -> orderService.resolveCheckoutFields(req, user))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("免费");
        }

        @Test
        void noIdentifierThrows() {
            Map<String, Object> req = Map.of("wallet_recharge", false);

            assertThatThrownBy(() -> orderService.resolveCheckoutFields(req, user))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("wallet_recharge、plan_id 或 item_id");
        }
    }

    @Nested
    class FulfillOrder {
        @Test
        void repricedStandardOrderUsesOriginalPendingAmountNotCurrentTemplate() {
            Order order = buildPendingOrder("OT-STANDARD-OLD", "plan", new BigDecimal("6800.00"));
            order.setPlanId(AccountLicensePlans.STANDARD_PLAN_ID);
            PlanTemplate plan = new PlanTemplate();
            plan.setId(order.getPlanId());
            plan.setPrice(new BigDecimal("3000.00"));
            plan.setActive(true);
            when(orderRepository.findByOutTradeNoForUpdate(order.getOutTradeNo())).thenReturn(Optional.of(order));
            when(planTemplateRepository.findById(plan.getId())).thenReturn(Optional.of(plan));

            assertThatThrownBy(() -> orderService.processAlipayNotify(order.getOutTradeNo(), "TRADE_SUCCESS",
                    "TRADE-OLD", "BUYER-OLD", new BigDecimal("3000.00")))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("支付金额不匹配");
            assertThat(order.getStatus()).isEqualTo("pending");
            assertThat(order.isFulfilled()).isFalse();
            verifyNoInteractions(walletService, entitlementService, webhookDispatcher);

            for (int callback = 0; callback < 2; callback++) {
                orderService.processAlipayNotify(order.getOutTradeNo(), "TRADE_SUCCESS",
                        "TRADE-OLD", "BUYER-OLD", new BigDecimal("6800.00"));
            }
            assertThat(order.getTotalAmount()).isEqualByComparingTo("6800.00");
            assertThat(order.isFulfilled()).isTrue();
            verify(walletService, times(1)).recordExternalPayment(order);
            verify(walletService, times(1)).recordOrderSpend(order);
            verify(entitlementService, times(1)).activatePlan(user, plan, order.getOutTradeNo());
            verify(webhookDispatcher, times(1)).publishPaymentPaid(order);
        }

        @Test
        void historicalPaidOrderKeepsSnapshotAmountAndFulfillsOnlyOnce() {
            Order order = buildPendingOrder("OT-LEGACY", "plan", new BigDecimal("0.01"));
            order.setPlanId("saas-permanent-growth");
            PlanTemplate plan = new PlanTemplate();
            plan.setId(order.getPlanId());
            plan.setPrice(new BigDecimal("99999.00"));
            plan.setActive(false);
            when(orderRepository.findByOutTradeNoForUpdate(order.getOutTradeNo())).thenReturn(Optional.of(order));
            when(planTemplateRepository.findById(plan.getId())).thenReturn(Optional.of(plan));

            for (int callback = 0; callback < 2; callback++) {
                orderService.processAlipayNotify(order.getOutTradeNo(), "TRADE_SUCCESS",
                        "TRADE-LEGACY", "BUYER-LEGACY", new BigDecimal("0.01"));
            }
            assertThatThrownBy(() -> orderService.processAlipayNotify(order.getOutTradeNo(), "TRADE_SUCCESS",
                    "TRADE-LEGACY", "BUYER-LEGACY", new BigDecimal("6800.00")))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("支付金额不匹配");

            assertThat(order.getTotalAmount()).isEqualByComparingTo("0.01");
            assertThat(order.isFulfilled()).isTrue();
            verify(walletService, times(1)).recordExternalPayment(order);
            verify(walletService, times(1)).recordOrderSpend(order);
            verify(entitlementService, times(1)).activatePlan(user, plan, order.getOutTradeNo());
            verify(webhookDispatcher, times(1)).publishPaymentPaid(order);
        }

        @Test
        void walletRechargeCreditsBalance() {
            Order order = buildPaidOrder("OT-W1", "wallet", new BigDecimal("50.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-W1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));
            Transaction txn = new Transaction();
            txn.setId(100L);
            when(walletService.credit(eq(user), eq(new BigDecimal("50.00")), anyString(), anyString(),
                    anyString(), anyString(), any(), anyString())).thenReturn(txn);

            orderService.fulfillOrder("OT-W1");

            verify(walletService).credit(eq(user), eq(new BigDecimal("50.00")), eq("alipay_recharge"),
                    anyString(), eq("OT-W1"), eq("OT-W1"), isNull(), anyString());
        }

        @Test
        void planOrderActivatesEntitlementAndGrantsTokens() {
            Order order = buildPaidOrder("OT-P1", "plan", new BigDecimal("199.00"));
            order.setPlanId("pro");
            when(orderRepository.findByOutTradeNoForUpdate("OT-P1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            PlanTemplate plan = new PlanTemplate();
            plan.setId("pro");
            when(planTemplateRepository.findById("pro")).thenReturn(Optional.of(plan));

            orderService.fulfillOrder("OT-P1");

            verify(walletService).recordExternalPayment(order);
            verify(walletService).recordOrderSpend(order);
            verify(entitlementService).activatePlan(user, plan, "OT-P1");
            verify(walletService).grantPlanMembershipTokenAllowance(order);
        }

        @Test
        void itemOrderCreatesPurchaseAndGrantsEntitlement() {
            Order order = buildPaidOrder("OT-I1", "item", new BigDecimal("29.90"));
            order.setItemId(42L);
            Purchase purchase = new Purchase();
            purchase.setId(84L);
            when(orderRepository.findByOutTradeNoForUpdate("OT-I1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));
            when(entitlementService.createPurchase(user, 42L, new BigDecimal("29.90")))
                    .thenReturn(purchase);

            orderService.fulfillOrder("OT-I1");

            verify(walletService).recordExternalPayment(order);
            verify(walletService).recordOrderSpend(order);
            verify(entitlementService).createPurchase(user, 42L, new BigDecimal("29.90"));
            verify(entitlementService).grantCatalogEntitlement(user, 42L, "OT-I1");
            verify(assetInstallCommandService).queuePaidItem(order, purchase);
        }

        @Test
        void customDeliveryOrderRecordsPaymentWithoutGrantingEntitlement() {
            Order order = buildPaidOrder("OT-CD1", "custom_delivery", new BigDecimal("8800.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-CD1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            orderService.fulfillOrder("OT-CD1");

            verify(walletService).recordExternalPayment(order);
            verify(walletService).recordOrderSpend(order);
            verifyNoInteractions(entitlementService);
            assertThat(order.isFulfilled()).isTrue();
            verify(webhookDispatcher).publishPaymentPaid(order);
        }

        @Test
        void unknownOrderKindThrows() {
            Order order = buildPaidOrder("OT-X1", "unknown_kind", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-X1")).thenReturn(Optional.of(order));

            assertThatThrownBy(() -> orderService.fulfillOrder("OT-X1"))
                    .isInstanceOf(IllegalStateException.class)
                    .hasMessageContaining("未知订单类型");
        }

        @Test
        void alreadyFulfilledOrderIsNoop() {
            Order order = buildPaidOrder("OT-D1", "item", new BigDecimal("10.00"));
            order.setFulfilled(true);
            when(orderRepository.findByOutTradeNoForUpdate("OT-D1")).thenReturn(Optional.of(order));

            orderService.fulfillOrder("OT-D1");

            verifyNoInteractions(walletService);
            verifyNoInteractions(entitlementService);
        }

        @Test
        void xpFailureDoesNotBlockFulfillment() {
            Order order = buildPaidOrder("OT-XP1", "item", new BigDecimal("10.00"));
            order.setItemId(1L);
            when(orderRepository.findByOutTradeNoForUpdate("OT-XP1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));
            doThrow(new RuntimeException("xp error")).when(accountLevelService).applyOrderXp(any());

            orderService.fulfillOrder("OT-XP1");

            verify(webhookDispatcher).publishPaymentPaid(order);
        }
    }

    @Nested
    class ProcessAlipayNotify {
        @Test
        void tradeSuccessFulfillsOrder() {
            Order order = buildPendingOrder("OT-N1", "item", new BigDecimal("10.00"));
            order.setItemId(1L);
            when(orderRepository.findByOutTradeNoForUpdate("OT-N1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            orderService.processAlipayNotify("OT-N1", "TRADE_SUCCESS", "TN-1", "B-1", new BigDecimal("10.00"));

            verify(orderRepository, atLeastOnce()).save(argThat(o -> "paid".equals(o.getStatus())));
        }

        @Test
        void amountMismatchThrows() {
            Order order = buildPendingOrder("OT-N2", "item", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-N2")).thenReturn(Optional.of(order));

            assertThatThrownBy(() -> orderService.processAlipayNotify("OT-N2", "TRADE_SUCCESS",
                    "TN-2", "B-2", new BigDecimal("5.00")))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("金额不匹配");
        }

        @Test
        void nonSuccessStatusIsNoop() {
            orderService.processAlipayNotify("OT-N3", "WAIT_BUYER_PAY", "TN-3", "B-3", null);
            verifyNoInteractions(orderRepository);
        }
    }

    @Nested
    class CancelPendingOrder {
        @Test
        void cancelsOwnPendingOrder() {
            Order order = buildPendingOrder("OT-C1", "item", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-C1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            boolean result = orderService.cancelPendingOrder(user, "OT-C1");

            assertThat(result).isTrue();
            verify(orderRepository).save(argThat(o -> "closed".equals(o.getStatus())));
        }

        @Test
        void cannotCancelOtherUsersOrder() {
            User other = new User();
            other.setId(999L);
            other.setUsername("other");
            other.setPasswordHash("hash");
            Order order = buildPendingOrder("OT-C2", "item", new BigDecimal("10.00"));
            order.setUser(other);
            when(orderRepository.findByOutTradeNoForUpdate("OT-C2")).thenReturn(Optional.of(order));

            assertThat(orderService.cancelPendingOrder(user, "OT-C2")).isFalse();
        }

        @Test
        void cannotCancelNonPendingOrder() {
            Order order = buildPaidOrder("OT-C3", "item", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNoForUpdate("OT-C3")).thenReturn(Optional.of(order));

            assertThat(orderService.cancelPendingOrder(user, "OT-C3")).isFalse();
        }

        @Test
        void nonexistentOrderReturnsFalse() {
            when(orderRepository.findByOutTradeNoForUpdate("OT-C4")).thenReturn(Optional.empty());

            assertThat(orderService.cancelPendingOrder(user, "OT-C4")).isFalse();
        }
    }

    @Nested
    class CloseExpiredPendingOrders {
        @Test
        void closesOrdersOlderThanMaxAge() {
            Order old1 = buildPendingOrder("OT-E1", "item", new BigDecimal("10.00"));
            old1.setCreatedAt(LocalDateTime.now().minusHours(2));
            Order old2 = buildPendingOrder("OT-E2", "item", new BigDecimal("20.00"));
            old2.setCreatedAt(LocalDateTime.now().minusHours(3));
            Order recent = buildPendingOrder("OT-E3", "item", new BigDecimal("30.00"));
            recent.setCreatedAt(LocalDateTime.now());
            Order paid = buildPaidOrder("OT-E4", "item", new BigDecimal("40.00"));
            paid.setCreatedAt(LocalDateTime.now().minusHours(5));

            when(orderRepository.findByStatusAndCreatedAtBefore(eq("pending"), any(LocalDateTime.class)))
                    .thenReturn(List.of(old1, old2));
            when(orderRepository.saveAll(any())).thenAnswer(inv -> inv.getArgument(0));

            int closed = orderService.closeExpiredPendingOrders(Duration.ofHours(1));

            assertThat(closed).isEqualTo(2);
        }
    }

    @Nested
    class ReconcileWithAlipay {
        @Test
        void reconcilesWechatWhenQueryReturnsSuccess() {
            Order order = buildPendingOrder("OT-R1", "item", new BigDecimal("10.00"));
            order.setPayType("wechat_native");
            when(orderRepository.findByOutTradeNo("OT-R1")).thenReturn(Optional.of(order));
            when(orderRepository.findByOutTradeNoForUpdate("OT-R1")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            Map<String, Object> wx = new HashMap<>();
            wx.put("ok", true);
            wx.put("trade_state", "SUCCESS");
            wx.put("transaction_id", "WX-T1");
            wx.put("payer_total_yuan", new BigDecimal("10.00"));
            when(wechatPayService.queryTransactionByOutTradeNo("OT-R1")).thenReturn(wx);

            orderService.reconcileWithAlipayIfUnfulfilled("OT-R1");

            verifyNoInteractions(alipayService);
            verify(orderRepository, atLeastOnce()).save(argThat(o -> "paid".equals(o.getStatus())));
        }

        @Test
        void skipsWechatWhenQueryNotSuccessful() {
            Order order = buildPendingOrder("OT-R1b", "item", new BigDecimal("10.00"));
            order.setPayType("wechat_native");
            when(orderRepository.findByOutTradeNo("OT-R1b")).thenReturn(Optional.of(order));
            when(wechatPayService.queryTransactionByOutTradeNo("OT-R1b")).thenReturn(Map.of("ok", false, "message", "NOTPAY"));

            orderService.reconcileWithAlipayIfUnfulfilled("OT-R1b");

            verifyNoInteractions(alipayService);
            verify(orderRepository, never()).save(any());
        }

        @Test
        void skipsAlreadyFulfilledPaidOrder() {
            Order order = buildPaidOrder("OT-R2", "item", new BigDecimal("10.00"));
            order.setFulfilled(true);
            when(orderRepository.findByOutTradeNo("OT-R2")).thenReturn(Optional.of(order));

            orderService.reconcileWithAlipayIfUnfulfilled("OT-R2");

            verifyNoInteractions(alipayService);
            verifyNoInteractions(wechatPayService);
        }

        @Test
        void reconcilesWhenAlipayReturnsTradeSuccess() {
            Order order = buildPendingOrder("OT-R3", "item", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNo("OT-R3")).thenReturn(Optional.of(order));
            when(orderRepository.findByOutTradeNoForUpdate("OT-R3")).thenReturn(Optional.of(order));
            when(orderRepository.save(any())).thenAnswer(inv -> inv.getArgument(0));

            Map<String, Object> queryResult = new HashMap<>();
            queryResult.put("ok", true);
            queryResult.put("trade_status", "TRADE_SUCCESS");
            queryResult.put("trade_no", "TN-R3");
            queryResult.put("buyer_id", "B-R3");
            queryResult.put("total_amount", "10.00");
            when(alipayService.queryOrder("OT-R3")).thenReturn(queryResult);

            orderService.reconcileWithAlipayIfUnfulfilled("OT-R3");

            verify(orderRepository, atLeastOnce()).save(argThat(o -> "paid".equals(o.getStatus())));
            verifyNoInteractions(wechatPayService);
        }

        @Test
        void noopsWhenAlipayQueryFails() {
            Order order = buildPendingOrder("OT-R4", "item", new BigDecimal("10.00"));
            when(orderRepository.findByOutTradeNo("OT-R4")).thenReturn(Optional.of(order));

            Map<String, Object> queryResult = Map.of("ok", false, "message", "not found");
            when(alipayService.queryOrder("OT-R4")).thenReturn(queryResult);

            orderService.reconcileWithAlipayIfUnfulfilled("OT-R4");

            verify(orderRepository, never()).save(any());
            verifyNoInteractions(wechatPayService);
        }
    }

    @Nested
    class BackfillPlanMembershipTokenGrants {
        @Test
        void creditsNewAndSkipsExisting() {
            Order o1 = buildPaidOrder("BF-1", "plan", new BigDecimal("199.00"));
            Order o2 = buildPaidOrder("BF-2", "plan", new BigDecimal("99.00"));
            when(orderRepository.findByOrderKindAndFulfilledTrueAndStatus("plan", "paid"))
                    .thenReturn(List.of(o1, o2));

            String idem1 = "wallet:credit:plan_membership_tokens:BF-1:membership-tokens";
            String idem2 = "wallet:credit:plan_membership_tokens:BF-2:membership-tokens";
            when(transactionRepository.findByIdempotencyKey(idem1)).thenReturn(Optional.empty());
            when(transactionRepository.findByIdempotencyKey(idem2)).thenReturn(Optional.of(new Transaction()));

            Map<String, Object> result = orderService.backfillPlanMembershipTokenGrants();

            assertThat(result.get("newly_credited")).isEqualTo(1);
            assertThat(result.get("already_had_token_grant")).isEqualTo(1);
            verify(walletService).grantPlanMembershipTokenAllowance(o1);
            verify(walletService, never()).grantPlanMembershipTokenAllowance(o2);
        }
    }

    @Nested
    class AdminCommerceActions {
        private User admin() {
            User admin = new User();
            admin.setId(99L);
            admin.setUsername("admin");
            admin.setPasswordHash("hash");
            admin.setAdmin(true);
            return admin;
        }

        @Test
        void cancelClosesProviderBeforeChangingLocalStatus() {
            Order order = buildPendingOrder("OT-ADMIN-CANCEL", "plan", new BigDecimal("100.00"));
            order.setPayType("alipay_page");
            when(orderRepository.findByOutTradeNoForUpdate(order.getOutTradeNo()))
                    .thenReturn(Optional.of(order));
            when(alipayService.closeOrder(order.getOutTradeNo()))
                    .thenReturn(Map.of("ok", true));
            when(orderRepository.save(order)).thenReturn(order);

            Order result = orderService.cancelPendingOrderAsAdmin(
                    admin(), order.getOutTradeNo(), "客户取消订单");

            assertThat(result.getStatus()).isEqualTo("closed");
            InOrder sequence = inOrder(alipayService, orderRepository);
            sequence.verify(alipayService).closeOrder(order.getOutTradeNo());
            sequence.verify(orderRepository).save(order);
        }

        @Test
        void cancelLeavesLocalOrderUntouchedWhenProviderCloseFails() {
            Order order = buildPendingOrder("OT-ADMIN-SAFE", "plan", new BigDecimal("100.00"));
            order.setPayType("alipay_page");
            when(orderRepository.findByOutTradeNoForUpdate(order.getOutTradeNo()))
                    .thenReturn(Optional.of(order));
            when(alipayService.closeOrder(order.getOutTradeNo()))
                    .thenReturn(Map.of("ok", false, "message", "provider down"));

            assertThatThrownBy(() -> orderService.cancelPendingOrderAsAdmin(
                    admin(), order.getOutTradeNo(), "客户取消订单"))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining("本次未改动订单");
            assertThat(order.getStatus()).isEqualTo("pending");
            verify(orderRepository, never()).save(order);
        }

        @Test
        void repriceReturnsExplicitPartialSuccessWhenReplacementPaymentFails() {
            Order original = buildPendingOrder("OT-ADMIN-REPRICE", "plan", new BigDecimal("100.00"));
            original.setPlanId("plan_enterprise");
            original.setPayType("alipay_page");
            when(orderRepository.findByOutTradeNoForUpdate(original.getOutTradeNo()))
                    .thenReturn(Optional.of(original));
            when(alipayService.closeOrder(original.getOutTradeNo()))
                    .thenReturn(Map.of("ok", true));
            when(orderRepository.save(any(Order.class))).thenAnswer(inv -> inv.getArgument(0));
            when(alipayService.createPagePay(anyString(), anyString(), eq(new BigDecimal("88.00")), anyString()))
                    .thenReturn(Map.of("ok", false, "message", "provider down"));

            Map<String, Object> result = orderService.repricePendingOrderAsAdmin(
                    admin(), original.getOutTradeNo(), new BigDecimal("88.00"),
                    "合同金额调整", "https://example.test/return");

            assertThat(result.get("ok")).isEqualTo(false);
            assertThat(result.get("partial_success")).isEqualTo(true);
            assertThat(original.getStatus()).isEqualTo("closed");
            assertThat(((Order) result.get("replacement_order")).getStatus()).isEqualTo("failed");
        }

        @Test
        void adminListingNormalizesFiltersAndPagination() {
            User admin = admin();
            when(orderRepository.findAllByOptionalStatus(eq("paid"), any(Pageable.class)))
                    .thenReturn(List.of());
            when(orderRepository.findAllByOptionalStatus(isNull(), any(Pageable.class)))
                    .thenReturn(List.of());
            when(orderRepository.countAllByOptionalStatus("paid")).thenReturn(3L);
            when(orderRepository.countAllByOptionalStatus(null)).thenReturn(4L);

            orderService.findAllForAdmin(admin, " PAID ", 900, -3);
            orderService.findAllForAdmin(admin, "  ", 0, 10);

            ArgumentCaptor<Pageable> pages = ArgumentCaptor.forClass(Pageable.class);
            verify(orderRepository).findAllByOptionalStatus(eq("paid"), pages.capture());
            verify(orderRepository).findAllByOptionalStatus(isNull(), pages.capture());
            assertThat(pages.getAllValues().get(0).getPageSize()).isEqualTo(500);
            assertThat(pages.getAllValues().get(0).getPageNumber()).isZero();
            assertThat(pages.getAllValues().get(1).getPageSize()).isEqualTo(1);
            assertThat(pages.getAllValues().get(1).getPageNumber()).isEqualTo(10);
            assertThat(orderService.countAllForAdmin(admin, " PAID ")).isEqualTo(3L);
            assertThat(orderService.countAllForAdmin(admin, null)).isEqualTo(4L);
        }

        @Test
        void adminActionsRejectMissingAuthorityOrderAndInvalidState() {
            User ordinary = new User();
            ordinary.setAdmin(false);
            assertThatThrownBy(() -> orderService.findAllForAdmin(null, null, 10, 0))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessage("需要管理员权限");
            assertThatThrownBy(() -> orderService.countAllForAdmin(ordinary, null))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessage("需要管理员权限");

            when(orderRepository.findByOutTradeNoForUpdate("missing"))
                    .thenReturn(Optional.empty());
            assertThatThrownBy(() -> orderService.cancelPendingOrderAsAdmin(
                    admin(), "missing", "不存在"))
                    .hasMessage("订单不存在");

            Order paid = buildPaidOrder("OT-ADMIN-PAID", "plan", new BigDecimal("100.00"));
            when(orderRepository.findByOutTradeNoForUpdate(paid.getOutTradeNo()))
                    .thenReturn(Optional.of(paid));
            assertThatThrownBy(() -> orderService.cancelPendingOrderAsAdmin(
                    admin(), paid.getOutTradeNo(), "错误取消"))
                    .hasMessage("只能取消待支付订单");
        }

        @Test
        void cancelSupportsUnopenedProviderOrderAndRejectsWechat() {
            Order localOnly = buildPendingOrder("OT-ADMIN-LOCAL", "plan", new BigDecimal("100.00"));
            when(orderRepository.findByOutTradeNoForUpdate(localOnly.getOutTradeNo()))
                    .thenReturn(Optional.of(localOnly));
            when(orderRepository.save(localOnly)).thenReturn(localOnly);
            assertThat(orderService.cancelPendingOrderAsAdmin(
                    admin(), localOnly.getOutTradeNo(), "未拉起支付"))
                    .extracting(Order::getStatus)
                    .isEqualTo("closed");
            verifyNoInteractions(alipayService);

            Order wechat = buildPendingOrder("OT-ADMIN-WECHAT", "plan", new BigDecimal("100.00"));
            wechat.setPayType("wechat_native");
            when(orderRepository.findByOutTradeNoForUpdate(wechat.getOutTradeNo()))
                    .thenReturn(Optional.of(wechat));
            assertThatThrownBy(() -> orderService.cancelPendingOrderAsAdmin(
                    admin(), wechat.getOutTradeNo(), "微信订单"))
                    .hasMessageContaining("微信待支付单需先完成微信支付关单");
            assertThat(wechat.getStatus()).isEqualTo("pending");
        }

        @Test
        void repriceValidatesAmountOrderStateAndDifference() {
            assertThatThrownBy(() -> orderService.repricePendingOrderAsAdmin(
                    admin(), "any", null, "改价", "return"))
                    .hasMessage("新金额必须大于 0");
            assertThatThrownBy(() -> orderService.repricePendingOrderAsAdmin(
                    admin(), "any", BigDecimal.ZERO, "改价", "return"))
                    .hasMessage("新金额必须大于 0");

            when(orderRepository.findByOutTradeNoForUpdate("missing-reprice"))
                    .thenReturn(Optional.empty());
            assertThatThrownBy(() -> orderService.repricePendingOrderAsAdmin(
                    admin(), "missing-reprice", BigDecimal.ONE, "改价", "return"))
                    .hasMessage("订单不存在");

            Order paid = buildPaidOrder("OT-ADMIN-PAID-REPRICE", "plan", new BigDecimal("100.00"));
            when(orderRepository.findByOutTradeNoForUpdate(paid.getOutTradeNo()))
                    .thenReturn(Optional.of(paid));
            assertThatThrownBy(() -> orderService.repricePendingOrderAsAdmin(
                    admin(), paid.getOutTradeNo(), new BigDecimal("88.00"), "改价", "return"))
                    .hasMessageContaining("不允许改价");

            Order same = buildPendingOrder("OT-ADMIN-SAME", "plan", new BigDecimal("100.00"));
            when(orderRepository.findByOutTradeNoForUpdate(same.getOutTradeNo()))
                    .thenReturn(Optional.of(same));
            assertThatThrownBy(() -> orderService.repricePendingOrderAsAdmin(
                    admin(), same.getOutTradeNo(), new BigDecimal("100.00"), "改价", "return"))
                    .hasMessage("新金额与原金额相同");
        }

        @Test
        void repriceReturnsReplacementPaymentOnSuccess() {
            Order original = buildPendingOrder("OT-ADMIN-REPRICE-OK", "plan", new BigDecimal("100.00"));
            original.setPlanId("plan_enterprise");
            original.setPayType("alipay_page");
            when(orderRepository.findByOutTradeNoForUpdate(original.getOutTradeNo()))
                    .thenReturn(Optional.of(original));
            when(alipayService.closeOrder(original.getOutTradeNo()))
                    .thenReturn(Map.of("ok", true));
            when(orderRepository.save(any(Order.class))).thenAnswer(inv -> inv.getArgument(0));
            when(alipayService.createPagePay(
                    anyString(), anyString(), eq(new BigDecimal("88.00")), anyString()))
                    .thenReturn(Map.of(
                            "ok", true,
                            "type", "page",
                            "redirect_url", "https://pay.example.test/next",
                            "qr_code", "qr-value"));

            Map<String, Object> result = orderService.repricePendingOrderAsAdmin(
                    admin(), original.getOutTradeNo(), new BigDecimal("88.00"),
                    "合同金额调整", "https://example.test/return");

            assertThat(result.get("ok")).isEqualTo(true);
            assertThat(result.get("status")).isEqualTo("replaced");
            assertThat(result.get("redirect_url")).isEqualTo("https://pay.example.test/next");
            assertThat(original.getStatus()).isEqualTo("closed");
            assertThat(((Order) result.get("replacement_order")).getTotalAmount())
                    .isEqualByComparingTo("88.00");
        }
    }
}
